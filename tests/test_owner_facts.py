"""Owner facts through a real loopback service and disposable SQLite store."""
from contextlib import closing
import json
import shutil
import sqlite3
from pathlib import Path

from test_http_service import ServerHarness
from test_http_web import run_node_module


class OwnerFactsTests(ServerHarness):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.james, self.owner = self.person('james')
        self.pm, self.steward = self.person('pm')
        self.alex, self.coordinator = self.person('alex')
        self.blair, self.viewer = self.person('blair')
        self.source = self.create_project(self.owner, 'Program')
        self.area = self.create_project(self.coordinator, 'Research')
        self.member(self.source, self.pm, 'coordinator', self.owner)
        self.member(self.source, self.blair, 'viewer', self.owner)
        self.member(self.area, self.blair, 'viewer', self.coordinator)

    def person(self, name):
        password = name + '-fixture-pass'
        return self.create_account(self.admin, name, password), self.login(name, password)[0]

    def member(self, project, person, role, token):
        self.expect(200, self.request('PUT', f'/v1/projects/{project}/members/{person}',
                                      {'role': role}, token=token))

    def expect(self, status, response):
        self.assertEqual(status, response.status, response.data)
        return response.data

    def provision(self, enabled=True, token=None):
        return self.request('PUT', '/v1/admin/owner-stewards', {
            'project_id': self.source, 'subject_id': self.james,
            'steward_id': self.pm, 'enabled': enabled,
        }, token=token or self.admin)

    def path(self, project=None, suffix=''):
        return f'/v1/projects/{project or self.source}/owner-facts{suffix}'

    def draft(self, key='draft-1', **fields):
        body = dict(subject_id=self.james, type='fact', stated_on='2026-12-03',
                    statement='The synthetic venue opens on Tuesdays.', links=[])
        body.update(fields)
        return self.request('POST', self.path(), body, token=self.steward, key='facts-' + key)

    def action(self, row, action, token=None, key=None, **fields):
        return self.request('POST', self.path(suffix=f"/{row['id']}/{action}"),
                            dict(expected_revision=row['revision'], **fields),
                            token=token or self.steward, key='facts-' + (key or action))

    def current(self, **fields):
        self.expect(200, self.provision())
        draft = self.expect(201, self.draft(**fields))
        return self.expect(200, self.action(draft, 'publish', safety_confirmed=True))

    def test_admin_provisions_audited_grant_for_exact_subject(self):
        self.expect(403, self.provision(token=self.owner))
        grant = self.expect(200, self.provision())
        self.assertEqual((self.james, self.pm, self.admin_user['id']),
                         (grant['subject_id'], grant['steward_id'], grant['recorded_by']))
        with closing(sqlite3.connect(self.store.records.path)) as db, db:
            self.assertEqual(1, db.execute('SELECT count(*) FROM owner_steward_events').fetchone()[0])
        other = self.expect(201, self.draft(subject_id=self.blair))
        self.expect(404, self.action(other, 'publish', safety_confirmed=True))

    def test_curated_read_requires_local_coordination_and_filters_references(self):
        private = {'project_id': self.source, 'task_id': self.source + '-private'}
        visible = {'project_id': self.area, 'task_id': self.area + '-visible'}
        written = self.current(links=[private, visible])
        self.expect(401, self.request('GET', self.path(self.area)))
        self.expect(404, self.request('GET', self.path(), token=self.coordinator))
        self.expect(403, self.request('GET', self.path(self.area), token=self.viewer))
        self.expect(403, self.request('GET', self.path(self.area), token=self.admin))
        listing = self.expect(200, self.request('GET', self.path(self.area), token=self.coordinator))
        row, = listing['items']
        self.assertEqual(written['id'], row['id'])
        self.assertEqual([visible], row['links'])
        self.assertEqual(self.pm, row['recorded_by']['id'])
        for name in ('source_project', 'provenance', 'approved_by', 'reason'):
            self.assertNotIn(name, row)
        self.assertNotIn(self.source + '-private', json.dumps(listing))

    def test_private_draft_and_exact_steward_review(self):
        self.expect(200, self.provision())
        draft = self.expect(201, self.draft())
        self.expect(404, self.request('GET', self.path(suffix='/' + draft['id']), token=self.viewer))
        personal = self.expect(200, self.request('GET', '/v1/me/owner?status=draft', token=self.owner))
        self.assertEqual([draft['id']], [item['id'] for item in personal['items']])
        source_public = self.expect(200, self.request('GET', self.path(), token=self.owner))
        self.assertEqual([], source_public['items'])
        self.expect(403, self.action(draft, 'publish', self.owner, safety_confirmed=True))
        self.expect(200, self.action(draft, 'safety-review', safety_confirmed=True))
        self.assertEqual(2, self.expect(200, self.action(draft, 'publish', self.owner))['revision'])

    def test_live_revocation_and_foreign_project_refuse_effect_and_replay(self):
        item = self.current()
        original = dict(item, revision=1)
        self.expect(200, self.action(original, 'publish', safety_confirmed=True))
        self.expect(404, self.request('POST', self.path(self.area, f"/{item['id']}/withdraw"),
                                     {'expected_revision': 2, 'reason': 'Synthetic removal.'},
                                     token=self.coordinator, key='facts-foreign'))
        self.expect(200, self.provision(enabled=False))
        self.expect(404, self.action(original, 'publish', safety_confirmed=True))
        self.member(self.source, self.pm, 'viewer', self.owner)
        self.expect(403, self.request('GET', self.path(), token=self.steward))

    def test_idempotency_cas_and_withdrawal_tombstone(self):
        body = 'Unique synthetic bulletin for the test.'
        item = self.current(statement=body)
        self.assertEqual(item['id'], self.expect(200, self.draft(statement=body))['id'])
        self.expect(409, self.draft(statement='A different bulletin.'))
        self.expect(409, self.action(dict(item, revision=1), 'withdraw', reason='No longer valid.'))
        self.expect(200, self.action(item, 'withdraw', reason='No longer valid.', key='withdraw-current'))
        for query in ('?status=history', '?status=history&q=bulletin', '?q=bulletin'):
            answer = self.expect(200, self.request('GET', self.path(self.area) + query, token=self.coordinator))
            self.assertNotIn(body, json.dumps(answer))
            if 'q=' in query:
                self.assertEqual([], answer['items'])
            else:
                self.assertEqual('withdrawn', answer['items'][0]['status'])
                self.assertIsNone(answer['items'][0]['statement'])
        self.assertNotIn(body, json.dumps(self.expect(200, self.draft(statement=body))))

    def test_supersession_updates_publication_and_invalidates_bound_cursor(self):
        first = self.current()
        second = self.expect(201, self.draft(key='draft-2', type='decision', statement='Use the new synthetic venue.'))
        other = self.expect(201, self.draft(key='draft-3', statement='Send the synthetic briefing on Fridays.'))
        self.expect(200, self.action(other, 'publish', safety_confirmed=True, key='publish-other'))
        query = '?limit=1'
        page = self.expect(200, self.request('GET', self.path(self.area) + query, token=self.coordinator))
        cursor = query + '&cursor=' + page['next_cursor']
        next_page = self.expect(200, self.request('GET', self.path(self.area) + cursor, token=self.coordinator))
        self.assertNotEqual(page['items'][0]['id'], next_page['items'][0]['id'])
        self.expect(409, self.request('GET', self.path() + cursor, token=self.steward))
        self.expect(200, self.action(first, 'supersede', successor_id=second['id'],
                                     successor_revision=1, reason='Schedule changed.', safety_confirmed=True))
        self.expect(409, self.request('GET', self.path(self.area) + cursor, token=self.coordinator))
        history = self.expect(200, self.request('GET', self.path(self.area) + '?status=history', token=self.coordinator))
        row = next(row for row in history['items'] if row['id'] == first['id'])
        self.assertEqual(('superseded', second['id']), (row['status'], row['superseded_by']))
        current = self.expect(200, self.request('GET', self.path(self.area), token=self.coordinator))
        self.assertEqual({second['id'], other['id']}, {r['id'] for r in current['items']})

    def test_ingestion_refuses_exclusions_and_client_attribution(self):
        self.expect(200, self.provision())
        for fields in (dict(statement='Office code: 12345'), dict(statement='password = fixture secret'),
                       dict(statement='First line\nSecond line'), dict(statement='Direction\u202e'),
                       dict(statement='Client data: synthetic'), dict(statement='Personal matter: synthetic'),
                       dict(recorded_by=self.james), dict(links=[{'url': 'https://example.invalid'}])):
            with self.subTest(fields=fields):
                response = self.draft(**fields)
                self.assertEqual(422, response.status, response.data)
                self.assertNotIn('fixture secret', response.body.decode())
        self.expect(201, self.draft())

    def test_import_preflight_digest_and_repeatable_source_identity(self):
        self.expect(200, self.provision())
        old = dict(source_row='legacy-001', type='fact', stated_on='2026-12-01',
                   statement='Synthetic older schedule.', status='superseded',
                   superseded_by='legacy-002', reason='Schedule updated.')
        new = dict(source_row='legacy-002', type='decision', stated_on='2026-12-02',
                   statement='Synthetic new schedule.', status='current')
        manifest = dict(schema_version=1, source_task=self.source + '-fixture-register',
                        subject_id=self.james, rows=[old, new])
        path = self.path(suffix='/import')
        dry = self.expect(200, self.request('POST', path, {'dry_run': True, 'manifest': manifest},
                                           token=self.steward))
        self.assertEqual(2, dry['created'])
        self.assertNotIn('Synthetic', json.dumps(dry))
        self.assertEqual([], self.expect(200, self.request('GET', self.path(), token=self.steward))['items'])
        body = dict(dry_run=False, manifest=manifest, safety_confirmed=True, manifest_sha256=dry['manifest_sha256'])
        self.expect(422, self.request('POST', path, dict(body, manifest_sha256='0' * 64),
                                     token=self.steward, key='import-1'))
        self.expect(403, self.request('POST', path, body, token=self.owner, key='import-1'))
        self.assertEqual(2, self.expect(200, self.request('POST', path, body, token=self.steward,
                                                         key='import-1'))['created'])
        self.assertEqual(0, self.expect(200, self.request('POST', path, body, token=self.steward,
                                                         key='import-2'))['created'])
        mixed = dict(manifest, rows=[dict(new, source_row='legacy-003'), dict(new, statement='Changed.')])
        self.expect(409, self.request('POST', path, {'dry_run': True, 'manifest': mixed}, token=self.steward))
        history = self.expect(200, self.request('GET', self.path(self.area) + '?status=history', token=self.coordinator))
        self.assertEqual(2, len(history['items']))
        self.assertNotIn('legacy-00', json.dumps(history))

    def test_sqlite_backup_retains_ledger_and_missing_table_fails_closed(self):
        row = self.current()
        from admin import copy_sqlite_consistently
        copied = self.tmp_path / 'restore.sqlite'
        copy_sqlite_consistently(self.store.records.path, copied)
        with closing(sqlite3.connect(copied)) as db:
            self.assertEqual((row['id'], 'current'), db.execute('SELECT id,status FROM owner_statements').fetchone())
        with closing(sqlite3.connect(self.store.records.path)) as db, db:
            db.execute('DROP TABLE owner_statements')
        self.expect(503, self.request('GET', self.path(), token=self.steward))

    def test_web_facts_tabs_history_and_safe_routing(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is unavailable')
        root = Path(__file__).resolve().parents[1]
        files = [root.joinpath(p).as_uri() for p in ('web/js/routes.js', 'web/js/views/owner_facts.js',
                                                    'tests/web_dom_shim.mjs')]
        script = """
import assert from 'node:assert/strict';
const [routes, view, shim] = process.argv.slice(1);
await import(shim);
const {matchRoute} = await import(routes);
assert.equal(matchRoute('/owner')?.name, 'ownerFacts');
assert.equal(matchRoute('/p/area/ownerfacts')?.name, 'projectOwnerFacts');
const {page} = await import(view);
const calls = [];
const api = {ownerFacts: async (pid, query) => {
    calls.push([pid, query]);
    return {items: [{id:'of-01', statement:'<img src=x>', type:'decision', status:'current',
      stated_on:'2026-12-03', recorded_by:{name:'PM'}, links:[{project_id:'area', task_id:'area-1'}]}]};
}};
const ctx = {api, href: p => '#' + p, query: new URLSearchParams('status=history')};
const result = await page(ctx, {pid:'area'});
assert.equal(calls.length, 1);
assert.equal(calls[0][1].status, 'history');
assert.ok(result.textContent.includes('Facts and decisions'));
assert.ok(result.textContent.includes('<img src=x>'));
assert.equal(result.querySelectorAll('img').length, 0);
assert.ok(Array.from(result.querySelectorAll('a')).some(a => a.attributes.href === '#/p/area/t/area-1'));
assert.ok(result.querySelector('label').textContent.includes('Search'));
"""
        result = run_node_module(self, node, script, *files)
        self.assertEqual(0, result.returncode, result.stderr)
