"""Phase B owner to-dos through the real loopback HTTP service."""
import base64
from contextlib import closing
import json
import shutil
import sqlite3
from pathlib import Path
import unittest

import test_owner_facts as phase_a
from test_http_web import run_node_module


class OwnerTodoTests(unittest.TestCase):
    def setUp(self):
        self.f = phase_a.OwnerFactsTests(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.expect(200, self.f.provision())
        self.items = self.project_path(self.f.source)

    @staticmethod
    def project_path(project):
        return f'/v1/projects/{project}/owner-todos'

    def request(self, code, method, path, body=None, token=None, key=None):
        return self.f.expect(code, self.f.request(method, path, body, token=token or self.f.owner,
                                                  key='todo-fixture-' + key if key else None))

    def add(self, *, key='add', token=None, code=201, **fields):
        values = dict(subject_id=self.f.james, horizon='now', title='Approve the synthetic schedule',
                      reason='The fixture team needs a date.', default_text='Keep the existing schedule.')
        values.update(fields)
        return self.request(code, 'POST', self.items, values, token=token or self.f.steward, key=key)

    def effect(self, code, row, action, *, token=None, key=None, **fields):
        return self.request(code, 'POST', f"{self.items}/{row['id']}/{action}",
                            dict(expected_revision=row['revision'], **fields), token=token,
                            key=key or action)

    def read(self, row, token=None, code=200):
        return self.request(code, 'GET', f"{self.items}/{row['id']}", token=token)

    def inbox(self, token):
        return self.request(200, 'GET', '/v1/me/notes', token=token)

    def agent_token(self, owner, name):
        created = self.request(201, 'POST', '/v1/agents',
                               {'name': name, 'working_directory': '/home/fixture/' + name,
                                'projects': [self.f.source]}, token=owner)
        self.request(200, 'PUT', f"/v1/projects/{self.f.source}/agents/{created['agent']['id']}/coordinator", {})
        return created['credential']['secret']

    def owner_worker_token(self):
        created = self.request(201, 'POST', f'/v1/projects/{self.f.source}/worker-credentials',
                               {'label': 'Fixture worker', 'scopes': ['read']})
        return created['credential']['secret']

    def test_eligible_coordinator_add_exact_private_audience_and_no_cross_project(self):
        self.f.member(self.f.source, self.f.alex, 'coordinator', self.f.owner)
        self.add(code=403, token=self.f.viewer)
        self.add(code=403, token=self.f.admin)
        self.add(code=404, subject_id=self.f.blair)
        row = self.add()
        self.assertEqual(self.f.pm, self.read(row)['raiser']['id'])
        self.read(row, self.f.steward)
        self.read(row, self.f.coordinator, code=404)
        self.read(row, self.f.viewer, code=404)
        self.request(404, 'GET', f"{self.project_path(self.f.area)}/{row['id']}", token=self.f.coordinator)
        self.assertEqual([], self.request(200, 'GET', self.items, token=self.f.coordinator)['items'])
        self.assertEqual([row['id']], [x['id'] for x in self.request(200, 'GET', '/v1/me/owner/todos')['items']])

    def test_answer_exactly_once_and_only_the_stored_account_gets_the_note(self):
        self.f.member(self.f.source, self.f.alex, 'coordinator', self.f.owner)
        row = self.add()
        self.effect(403, row, 'answer', token=self.f.steward, answer='A coordinator cannot answer.')
        self.effect(422, row, 'answer', answer='An answer.', recipient_id=self.f.alex)
        answered = self.effect(200, row, 'answer', answer='Use the scheduled date.')
        self.assertEqual(answered, self.effect(200, row, 'answer', answer='Use the scheduled date.'))
        self.effect(409, row, 'answer', key='fresh', answer='Use the scheduled date.')
        self.assertNotIn('owner_replies', self.inbox(self.f.coordinator))
        self.assertNotIn('owner_replies', self.inbox(self.f.owner))
        note, = self.inbox(self.f.steward)['owner_replies']
        notes = f'/v1/projects/{self.f.source}/notes'
        self.assertEqual([note], self.request(200, 'GET', notes, token=self.f.steward)['owner_replies'])
        self.assertNotIn('owner_replies', self.request(200, 'GET', notes, token=self.f.coordinator))
        self.assertEqual((row['id'], 'Use the scheduled date.'), (note['todo_id'], note['body']))
        self.request(404, 'POST', f"/v1/projects/{self.f.source}/owner-replies/{note['id']}/seen",
                     {}, token=self.f.coordinator)
        self.request(200, 'POST', f"/v1/projects/{self.f.source}/owner-replies/{note['id']}/seen",
                     {}, token=self.f.steward)
        self.assertNotIn('owner_replies', self.inbox(self.f.steward))

    def test_subject_credentials_cannot_read_or_answer_the_accounts_private_todo(self):
        row = self.add()
        credentials = {'agent': self.agent_token(self.f.owner, 'owner-agent'),
                       'worker': self.owner_worker_token()}
        for name, token in credentials.items():
            with self.subTest(credential=name, surface='detail'):
                self.read(row, token, code=404)
            with self.subTest(credential=name, surface='project list'):
                self.assertEqual([], self.request(200, 'GET', self.items, token=token)['items'])
            with self.subTest(credential=name, surface='answer'):
                self.effect(404, row, 'answer', token=token, answer='Credential must not answer.')
        self.assertEqual('open', self.read(row)['status'])
        self.assertNotIn('owner_replies', self.inbox(self.f.steward))

    def test_personal_todo_list_refuses_granted_agent_and_worker_credentials(self):
        self.add()
        agent = self.agent_token(self.f.owner, 'list-agent')
        worker = self.owner_worker_token()
        self.request(200, 'GET', '/v1/me/owner/todos')
        for name, token in (('coordinating agent', agent), ('worker', worker)):
            with self.subTest(credential=name):
                self.request(403, 'GET', '/v1/me/owner/todos', token=token)

    def test_steward_agent_cannot_act_as_the_named_person(self):
        row = self.add()
        answered = self.effect(200, row, 'answer', answer='Use the scheduled date.')
        agent = self.agent_token(self.f.steward, 'steward-agent')
        self.read(answered, agent, code=404)
        fields = dict(type='decision', statement='Use the condensed synthetic schedule.')
        self.effect(404, answered, 'promote', token=agent, **fields)
        self.effect(201, answered, 'promote', token=self.f.steward, **fields)

    def test_my_work_counts_own_todos_only_before_and_after_other_subject_changes(self):
        self.f.member(self.f.source, self.f.alex, 'owner', self.f.admin)
        self.add()
        work = '/v1/me/work'
        before = self.request(200, 'GET', work)['owner_attention']
        self.assertEqual({'open_todos': 1, 'unread_replies': 0}, before)
        self.assertNotIn('owner_attention', self.request(200, 'GET', work, token=self.f.coordinator))
        other = self.add(key='other', subject_id=self.f.alex)
        self.assertEqual(before, self.request(200, 'GET', work)['owner_attention'])
        self.assertEqual(before, self.request(200, 'GET', work, token=self.f.coordinator)['owner_attention'])
        self.effect(200, other, 'close', token=self.f.coordinator, reason='Decided separately.')
        self.assertEqual(before, self.request(200, 'GET', work)['owner_attention'])
        self.assertNotIn('owner_attention', self.request(200, 'GET', work, token=self.f.coordinator))

    def test_answer_and_addressed_note_roll_back_together(self):
        row = self.add()
        with closing(sqlite3.connect(self.f.store.records.path)) as db, db:
            db.execute("""CREATE TRIGGER fixture_no_reply BEFORE INSERT ON owner_todo_replies
                          BEGIN SELECT RAISE(ABORT, 'fixture rejected notice'); END""")
        self.effect(503, row, 'answer', answer='Atomic fixture answer.')
        self.assertEqual('open', self.read(row)['status'])
        self.assertNotIn('owner_replies', self.inbox(self.f.steward))
        with closing(sqlite3.connect(self.f.store.records.path)) as db, db:
            db.execute('DROP TRIGGER fixture_no_reply')
        self.effect(200, row, 'answer', answer='Atomic fixture answer.')
        self.assertEqual(1, len(self.inbox(self.f.steward)['owner_replies']))

    def test_demoted_raiser_never_receives_answer_and_steward_can_reassign(self):
        self.f.member(self.f.source, self.f.alex, 'coordinator', self.f.owner)
        row = self.add(token=self.f.coordinator)
        self.f.member(self.f.source, self.f.alex, 'viewer', self.f.owner)
        self.read(row, self.f.coordinator, code=404)
        answered = self.effect(200, row, 'answer', answer='Store this until it can be delivered.')
        self.assertEqual('pending', self.read(answered, self.f.steward)['delivery'])
        self.assertNotIn('owner_replies', self.inbox(self.f.coordinator))
        self.effect(403, answered, 'reassign', recipient_kind='account', recipient_id=self.f.pm,
                    reason='The old recipient lost access.')
        recipient, token = self.f.person('new-recipient')
        self.f.member(self.f.source, recipient, 'coordinator', self.f.owner)
        self.effect(200, answered, 'reassign', token=self.f.steward, recipient_kind='account',
                    recipient_id=recipient, reason='The old recipient lost access.')
        note, = self.inbox(token)['owner_replies']
        self.assertEqual((answered['id'], 'Store this until it can be delivered.'), (note['todo_id'], note['body']))
        self.assertNotIn('Approve the synthetic schedule', json.dumps(note))
        self.assertNotIn('The fixture team needs a date.', json.dumps(note))
        self.read(answered, token, code=404)

    def test_promotion_links_private_answer_and_requires_steward_review_to_publish(self):
        row = self.add(links=[dict(project_id=self.f.source, task_id=self.f.source + '-private')])
        answered = self.effect(200, row, 'answer', answer='This is the private fixture answer.')
        fields = dict(type='decision', statement='Use the condensed synthetic schedule.')
        promoted = self.effect(201, answered, 'promote', **fields)
        self.assertEqual(promoted, self.effect(200, answered, 'promote', **fields))
        self.effect(409, answered, 'promote', key='another-promotion', **fields)
        self.assertEqual(promoted['id'], self.read(row)['statement_id'])
        fact = self.request(200, 'GET', f"/v1/projects/{self.f.source}/owner-facts/{promoted['id']}")
        self.assertEqual(row['id'], fact['source_todo_id'])
        self.assertEqual([], fact['links'])
        self.assertNotIn('private fixture answer', json.dumps(fact))
        self.f.expect(403, self.f.action(promoted, 'publish', self.f.owner, safety_confirmed=True))
        self.f.expect(200, self.f.action(promoted, 'publish', safety_confirmed=True))
        curated = self.request(200, 'GET', self.f.path(self.f.area), token=self.f.coordinator)
        self.assertNotIn(row['id'], json.dumps(curated))
        self.assertNotIn('private fixture answer', json.dumps(curated))

    def test_promotion_refuses_a_disabled_subject_without_creating_a_statement(self):
        self.f.member(self.f.source, self.f.alex, 'owner', self.f.admin)
        row = self.add()
        answered = self.effect(200, row, 'answer', answer='This is the private fixture answer.')
        self.request(200, 'POST', f'/v1/accounts/{self.f.james}/disable', {}, token=self.f.admin)
        self.effect(404, answered, 'promote', token=self.f.steward, type='decision',
                    statement='Use the condensed synthetic schedule.')
        current = self.read(answered, self.f.steward)
        self.assertEqual(answered['revision'], current['revision'])
        self.assertIsNone(current['statement_id'])

    def test_reopen_is_limited_to_unanswered_archives_and_the_current_audience(self):
        self.f.member(self.f.source, self.f.alex, 'coordinator', self.f.owner)
        raiser = self.agent_token(self.f.coordinator, 'original-raiser')
        row = self.add(token=raiser)
        for index, (action, actor) in enumerate((('close', self.f.owner), ('cancel', self.f.steward),
                                                  ('close', raiser))):
            archived = self.effect(200, row, action, key=f'archive-{index}', reason='Set aside.')
            self.effect(404, archived, 'reopen', token=self.f.coordinator, key=f'outsider-{index}',
                        reason='A different identity.')
            row = self.effect(200, archived, 'reopen', token=actor, key=f'reopen-{index}',
                              reason='Resume the discussion.')
            self.assertEqual('open', row['status'])
        answered = self.effect(200, row, 'answer', answer='Use the scheduled date.')
        closed = self.effect(200, answered, 'close', key='close-answered', reason='Complete.')
        self.effect(409, closed, 'reopen', reason='Already answered.')

    def test_archive_order_paging_and_overdue_have_no_automatic_effect(self):
        self.assertNotIn('owner_attention', self.request(200, 'GET', '/v1/me/work'))
        last = self.add(key='last', horizon='no-rush')
        middle = self.add(key='middle', horizon='next-office-visit')
        first = self.add(key='first', due_at='2026-01-01T00:00:00-05:00')
        listed = self.request(200, 'GET', '/v1/me/owner/todos')
        self.assertEqual([first['id'], middle['id'], last['id']], [row['id'] for row in listed['items']])
        self.assertTrue(listed['items'][0]['overdue'])
        self.assertEqual('Keep the existing schedule.', listed['items'][0]['default_text'])
        self.assertEqual('open', listed['items'][0]['status'])
        attention = self.request(200, 'GET', '/v1/me/work')['owner_attention']
        self.assertEqual(3, attention['open_todos'])
        page = self.request(200, 'GET', '/v1/me/owner/todos?limit=1')
        self.effect(200, first, 'close', reason='Decided separately.')
        self.request(409, 'GET', '/v1/me/owner/todos?limit=1&cursor=' + page['next_cursor'])
        archive = self.request(200, 'GET', '/v1/me/owner/todos?status=archive')
        self.assertEqual([first['id']], [row['id'] for row in archive['items']])
        restored = self.effect(200, archive['items'][0], 'reopen', reason='Return it to the open list.')
        self.assertEqual('open', self.read(restored)['status'])
        self.assertNotIn('owner_replies', self.inbox(self.f.steward))

    def test_list_cursors_hide_the_global_sequence_and_ignore_unrelated_events(self):
        self.f.member(self.f.source, self.f.alex, 'owner', self.f.admin)
        first = self.add(key='first')
        second = self.add(key='second', horizon='no-rush')
        readers = ((self.items + '?limit=1', self.f.steward),
                   ('/v1/me/owner/todos?limit=1', self.f.owner))
        before = [self.request(200, 'GET', path, token=token)['next_cursor'] for path, token in readers]
        foreign = self.add(key='unrelated', token=self.f.coordinator, subject_id=self.f.alex)
        self.effect(200, foreign, 'close', token=self.f.coordinator, key='close-unrelated',
                    reason='Decided separately.')
        for (path, token), cursor in zip(readers, before):
            with self.subTest(path=path, phase='unrelated'):
                self.assertEqual(cursor, self.request(200, 'GET', path, token=token)['next_cursor'])
                page = self.request(200, 'GET', path + '&cursor=' + cursor, token=token)
                self.assertEqual([second['id']], [row['id'] for row in page['items']])
        self.effect(200, first, 'close', reason='Decided separately.')
        self.add(key='replacement', horizon='next-office-visit')
        for (path, token), cursor in zip(readers, before):
            with self.subTest(path=path, phase='visible'):
                self.request(409, 'GET', path + '&cursor=' + cursor, token=token)
                refreshed = self.request(200, 'GET', path, token=token)['next_cursor']
                self.assertNotEqual(cursor, refreshed)
                envelope = json.loads(base64.urlsafe_b64decode(refreshed + '=' * (-len(refreshed) % 4)))
                self.assertIsInstance(envelope['x'][0], str)
                self.assertRegex(envelope['x'][0], r'^[0-9a-f]{64}$')

    def test_actor_and_multiline_or_sensitive_content_are_refused(self):
        for fields in (dict(raiser_id=self.f.owner), dict(reason='Office code: 12345'),
                       dict(default_text='One\nTwo'), dict(due_at='2026-12-01')):
            with self.subTest(fields=fields):
                self.add(code=422, **fields)
        row = self.add()
        self.effect(422, row, 'answer', answer='A first line\nA second line')
        self.effect(422, row, 'answer', answer='password: fixture')
        self.assertEqual('open', self.read(row)['status'])

    def test_agent_reply_attention_body_free_and_only_the_raiser_wakes(self):
        agent = self.request(201, 'POST', '/v1/agents', {
            'name': 'Fixture coordinator', 'working_directory': '/home/fixture/coord',
            'projects': [self.f.source]}, token=self.f.steward)
        fellow = self.request(201, 'POST', '/v1/agents', {
            'name': 'Another coordinator', 'working_directory': '/home/fixture/another',
            'projects': [self.f.source]}, token=self.f.steward)
        for created in (agent, fellow):
            self.request(200, 'PUT', f"/v1/projects/{self.f.source}/agents/{created['agent']['id']}/coordinator", {})
        token = agent['credential']['secret']
        other = fellow['credential']['secret']
        row = self.add(token=token)
        watch = '/v1/agents/me/wait?form=coordinator'
        previous = self.request(200, 'GET', watch, token=token)
        other_previous = self.request(200, 'GET', watch, token=other)
        self.effect(200, row, 'answer', answer='Private fixture answer for one agent.')
        raised = self.request(200, 'GET', watch + '&since=' + previous['fingerprint'], token=token)
        unaffected = self.request(200, 'GET', watch + '&since=' + other_previous['fingerprint'], token=other)
        self.assertTrue(raised['changed'])
        self.assertIn('owner_replies', raised)
        self.assertNotIn('Private fixture answer', json.dumps(raised))
        self.assertNotIn('owner_replies', unaffected)
        self.assertNotIn('owner_replies', self.inbox(other))
        self.assertNotIn('owner_replies', self.inbox(self.f.steward))
        self.assertEqual(row['id'], self.inbox(token)['owner_replies'][0]['todo_id'])

    def test_owner_page_shows_escaped_todo_content_and_one_line_form(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is unavailable')
        root = Path(__file__).resolve().parents[1]
        files = [root.joinpath(p).as_uri() for p in ('web/js/views/owner_todos.js', 'tests/web_dom_shim.mjs')]
        script = """
import assert from 'node:assert/strict';
const [view, shim] = process.argv.slice(1);
await import(shim);
const {page} = await import(view);
const ctx = {href:p=>'#'+p, query:new URLSearchParams(), api:{ownerTodos:async()=>({items:[
 {id:'ot-example',project:'sample',title:'<img src=x>',reason:'Synthetic reason',default_text:'Keep date',
  raiser:{name:'Coordinator'},horizon:'now',status:'open',overdue:true,revision:1}
]})}};
const root = await page(ctx);
assert.ok(root.textContent.includes('Now'));
assert.ok(root.textContent.includes('Keep date'));
assert.ok(root.textContent.includes('<img src=x>'));
assert.equal(root.querySelectorAll('img').length, 0);
assert.equal(root.querySelector('input').attributes.type, 'text');
"""
        result = run_node_module(self, node, script, *files)
        self.assertEqual(0, result.returncode, result.stderr)
