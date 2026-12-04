"""Grant-scoped HTTP coordinator wait, including the real endpoint/CLI fact."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import waiting
from http_auth import authority_request
from http_authority import CAP_COORDINATE
import http_authority
from http_auth import HttpError
import test_coordinator_grant as grants
import test_coordinator_grant_real as native


class CoordinatorWaitTests(grants.Grants):
    def wait(self, token=None, query=''):
        return self.request('GET', '/v1/agents/me/wait?form=coordinator' + query,
                            token=token or self.agent)

    def test_no_grant_and_worker_credentials_are_refused_before_a_read(self):
        with mock.patch.object(self.backend, 'coordinator_wait') as read:
            self.assertEqual(403, self.wait().status)
            worker, _credential = self.worker_of('olive', 'wait-worker')
            self.assertEqual(403, self.wait(worker).status)
            read.assert_not_called()

    def test_grant_revocation_and_owner_demotion_are_live(self):
        self.assertEqual(200, self.grant().status)
        self.assertEqual(200, self.wait().status)
        self.assertEqual(200, self.grant(method='DELETE').status)
        with mock.patch.object(self.backend, 'coordinator_wait') as read:
            self.assertEqual(403, self.wait().status)
            read.assert_not_called()
        self.assertEqual(200, self.grant().status)
        self.assertEqual(200, self.member('cora', 'contributor').status)
        self.assertEqual(403, self.wait().status)

    def test_one_project_reuses_projection_and_since_compares_without_scheduling(self):
        self.assertEqual(200, self.grant().status)
        task, _contribution = self.deliver(self.tokens['carl'])
        expected = self.backend.coordinator_wait(self.project, self.service.authenticate(self.agent), 15)
        with mock.patch.object(self.backend, 'read_tasks', wraps=self.backend.read_tasks) as read:
            answer = self.wait()
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(1, read.call_count)
        self.assertEqual(expected['fingerprint'], answer.data['fingerprint'])
        self.assertEqual(expected['triggers'], answer.data['triggers'])
        self.assertIn(task, [r['task'] for r in answer.data['triggers']['awaiting-review']])
        same = self.wait(query='&since=' + answer.data['fingerprint'])
        self.assertIs(False, same.data['changed'])
        self.assertIs(True, self.wait(query='&since=wait1:' + '0' * 64).data['changed'])

    def test_opt_in_review_activity_counts_other_records_without_directing_the_assignee(self):
        import lane_state
        from reserved_comments import DELEGATION_PREFIX

        self.assertEqual(200, self.grant().status)
        task, _ = self.deliver(self.tokens['carl'])
        base = self.base(task)
        clock = [self.service._now()]
        self.service._now = lambda: clock[0]

        def checkpoint(token, blockers=()):
            brief = self.request('GET', base + '/brief', token=token)
            self.assertEqual(200, brief.status, brief.data)
            saved = self.request('POST', base + '/checkpoints', {
                'schema_version': 1, 'previous': (brief.data['checkpoint'] or {}).get('id'),
                'activity_cursor': brief.data.get('activity_cursor'), 'source_commit': '', 'branch': '',
                'intent': 'Implement', 'acceptance': 'Ready', 'summary': 'Waiting for review',
                'next_action': 'Read the review', 'open_items': list(blockers), 'resolved': [],
            }, token=token)
            self.assertEqual(201, saved.status, saved.data)

        def message(token, body):
            reply = self.request('POST', base + '/comments', {'text': body}, token=token)
            self.assertEqual(201, reply.status, reply.data)
            return reply.data['comment']['id']

        def fact(extra=''):
            answer = self.wait(query='&comments=others' + extra)
            self.assertEqual(200, answer.status, answer.data)
            row = next(row for row in answer.data['triggers']['awaiting-review'] if row['task'] == task)
            return answer.data, row

        without_checkpoint, _ = fact()
        checkpoint(self.agent)
        self.assertEqual(without_checkpoint['fingerprint'], fact()[0]['fingerprint'])
        checkpoint(self.tokens['carl'])
        quiet, initial = fact()
        self.assertEqual((0, 'reviewer'), (initial['newer_activity_by_others'], initial['next_actor']))
        default = self.wait().data['fingerprint']
        clock[0] += 2
        message(self.agent, 'The caller writes a plain comment')
        checkpoint(self.agent)
        # Add records as a stored fixture because raw comment writes reserve these prefixes.
        # Each is written by both the caller and an otherwise authorized, different actor.
        def records(author):
            with self.service.store.lock:
                task_row = self.backend.state['tasks'][task]
                for index, prefix in enumerate((lane_state.PREFIX, DELEGATION_PREFIX)):
                    entry_id = 'stored-record-%s-%s' % (author, index)
                    stamp = task_row['updated_at']
                    body = prefix + '{}'
                    task_row['comments'].append({'id': entry_id, 'author': author, 'text': body, 'created_at': stamp})
                    self.backend.state['events'].append({'entry_id': entry_id, 'task': task, 'action': 'comment',
                                                         'actor': author, 'detail': body, 'time': stamp})
        records(self.service.authenticate(self.agent).actor)
        same, scoped = fact('&timeout=1&since=' + quiet['fingerprint'])
        self.assertFalse(same['changed'])
        self.assertTrue(same['wait']['timed_out'])
        self.assertEqual(quiet['comments'], same['comments'])
        self.assertEqual(initial, scoped)
        self.assertNotEqual(default, self.wait().data['fingerprint'])
        records(self.ids['cora'])
        other_records, recorded = fact('&since=' + quiet['fingerprint'])
        self.assertTrue(other_records['changed'])
        self.assertEqual((2, 'reviewer'), (recorded['newer_activity_by_others'], recorded['next_actor']))
        record_id = 'stored-record-%s-1' % self.ids['cora']
        self.assertEqual([record_id], [p['comment'] for p in other_records['comments']])

        # The assignee is another actor to the caller, but cannot direct their own move.
        by_holder = message(self.tokens['carl'], 'A comment by the assignee')
        changed, holder = fact()
        self.assertNotEqual(other_records['fingerprint'], changed['fingerprint'])
        self.assertEqual((3, 'reviewer'), (holder['newer_activity_by_others'], holder['next_actor']))
        by_account = message(self.tokens['cora'], 'The caller account is a different actor')
        changed, directed = fact()
        self.assertEqual((4, 'assignee'), (directed['newer_activity_by_others'], directed['next_actor']))
        self.assertEqual({by_holder, by_account, record_id}, {row['comment'] for row in changed['comments']})
        # An own checkpoint still wakes the wait when it introduces a real blocker.
        checkpoint(self.agent, [{'id': 'blocked', 'kind': 'blocker', 'text': 'Needs a decision'}])
        blocked, row = fact()
        self.assertNotEqual(changed['fingerprint'], blocked['fingerprint'])
        self.assertEqual((4, 1), (row['newer_activity_by_others'], row['blocking_items']))

    def test_opt_in_holder_checkpoint_acknowledges_a_director_comment(self):
        self.assertEqual(200, self.grant().status)
        task, _ = self.deliver(self.agent)
        base = self.base(task)
        written = self.request('POST', base + '/comments', {'text': 'Please check the result'},
                               token=self.tokens['olive'])
        self.assertEqual(201, written.status, written.data)

        def next_actor():
            answer = self.wait(query='&comments=others')
            self.assertEqual(200, answer.status, answer.data)
            return next(row['next_actor'] for row in answer.data['triggers']['awaiting-review']
                        if row['task'] == task)

        self.assertEqual('assignee', next_actor())
        brief = self.request('GET', base + '/brief', token=self.agent)
        saved = self.request('POST', base + '/checkpoints', {
            'schema_version': 1, 'previous': None, 'activity_cursor': brief.data['activity_cursor'],
            'intent': 'Implement', 'acceptance': 'Ready', 'summary': 'Checked', 'next_action': 'Await review',
        }, token=self.agent)
        self.assertEqual(201, saved.status, saved.data)
        self.assertEqual('reviewer', next_actor())

    def test_opt_in_review_count_omits_catalog_records_stored_on_the_task(self):
        stamp = '2026-09-15T10:00:00Z'
        plain = {'id': '1', 'author': 'director', 'text': 'A plain task comment', 'created_at': stamp}
        record = {'id': '2', 'author': 'director', 'text': 'Kind: reference-v1\n{}', 'created_at': stamp}
        task = {'id': 'task-1', 'assignee': 'holder', 'comments': [plain]}
        # Feed the count projection an unfiltered row so its own guard is exercised.
        project_fields = self.backend._coordinator_comment_fields
        before = project_fields(task, saved=[], unreadable=False, caller='caller')
        after = project_fields(dict(task, comments=[plain, record]), saved=[], unreadable=False, caller='caller')
        self.assertEqual(1, before['newer_activity_by_others'])
        self.assertEqual(1, after['newer_activity_by_others'])
        self.assertEqual(before, after)

    def test_a_raised_fault_wakes_the_coordinator_wait_and_changes_the_fingerprint(self):
        import lane_state
        from requirements import canonical_bytes
        self.assertEqual(200, self.grant().status)
        task, _contribution = self.deliver(self.tokens['carl'])
        before = self.wait().data
        self.assertEqual([], before['triggers']['needs-investigation'])
        carl = self.ids['carl']
        comments = self.backend.state['tasks'][task].setdefault('comments', [])
        comments.append({'id': 'comment_fault_checkpoint', 'issue_id': task, 'author': carl,
                         'text': 'a checkpoint', 'created_at': '2026-09-15T10:00:00+00:00'})
        payload = {'schema_version': 1, 'task': task, 'checkpoint': 'comment_fault_checkpoint',
                   'state': 'needs-investigation', 'reason': 'the merge slot is stuck'}
        comments.append({'id': 'comment_fault', 'issue_id': task, 'author': carl,
                         'text': lane_state.PREFIX + canonical_bytes(payload).decode(),
                         'created_at': '2026-09-15T10:00:00+00:00'})
        after = self.wait(query='&since=' + before['fingerprint'])
        self.assertEqual(200, after.status, after.data)
        self.assertIs(True, after.data['changed'])
        rows = after.data['triggers']['needs-investigation']
        self.assertEqual([(carl, 'the merge slot is stuck', task)],
                         [(row['actor'], row['reason'], row['task']) for row in rows])
        self.assertIn(task, [row['task'] for row in after.data['triggers']['awaiting-review']])

    def test_many_open_raises_show_five_earlier_and_how_many_are_omitted(self):
        import lane_state
        from requirements import canonical_bytes
        self.assertEqual(200, self.grant().status)
        task, _contribution = self.deliver(self.tokens['carl'])
        carl = self.ids['carl']
        comments = self.backend.state['tasks'][task].setdefault('comments', [])
        for number in range(8):
            stamp = '2026-09-15T10:%02d:00+00:00' % number
            comments.append({'id': 'comment_cp%d' % number, 'issue_id': task, 'author': carl,
                             'text': 'a checkpoint', 'created_at': stamp})
            payload = {'schema_version': 1, 'task': task, 'checkpoint': 'comment_cp%d' % number,
                       'state': 'needs-investigation', 'reason': 'reason %d' % number}
            comments.append({'id': 'comment_raise%d' % number, 'issue_id': task, 'author': carl,
                             'text': lane_state.PREFIX + canonical_bytes(payload).decode(),
                             'created_at': stamp})
        row = self.wait().data['triggers']['needs-investigation'][0]
        self.assertEqual('reason 7', row['reason'])
        self.assertEqual(['reason %d' % number for number in range(2, 7)], row['earlier'])
        self.assertEqual(2, row['earlier_omitted'])

    def test_only_projects_with_effective_grants_are_read_and_multiple_are_namespaced(self):
        beta = self.create_project(self.admin, 'Beta')
        self.assertEqual(200, self.member('cora', 'coordinator', project=beta, token=self.admin).status)
        secret, agent_id = self.agent_with_id('cora', 'Two-projects', projects=[self.project, beta])
        self.assertEqual(200, self.grant(agent_id).status)
        with mock.patch.object(self.backend, 'coordinator_wait', wraps=self.backend.coordinator_wait) as read:
            first = self.wait(secret)
        self.assertEqual([self.project], [call.args[0] for call in read.call_args_list])
        self.assertNotIn(beta, json.dumps(first.data))
        self.assertEqual(200, self.grant(agent_id, project=beta, token=self.admin).status)
        with mock.patch.object(self.backend, 'coordinator_wait', wraps=self.backend.coordinator_wait) as read:
            both = self.wait(secret)
        self.assertEqual(sorted([self.project, beta]), [call.args[0] for call in read.call_args_list])
        self.assertEqual(sorted([self.project, beta]), both.data['projects'])
        self.assertNotEqual(first.data['fingerprint'], both.data['fingerprint'])
        self.assertEqual(both.data['fingerprint'], self.wait(secret).data['fingerprint'])

    def test_opt_in_comments_and_counts_are_scoped_per_granted_project(self):
        alpha = self.project
        beta = self.create_project(self.admin, 'Beta')
        self.assertEqual(200, self.member('cora', 'coordinator', project=beta, token=self.admin).status)
        secret, agent_id = self.agent_with_id('cora', 'Two-projects', projects=[alpha, beta])
        self.assertEqual(200, self.grant(agent_id).status)
        visible, _ = self.deliver(self.tokens['carl'])
        with mock.patch.object(self, 'project', beta):
            hidden, _ = self.deliver(self.tokens['cora'])
            hidden_path = self.base(hidden) + '/comments'

        def fact():
            answer = self.wait(secret, '&comments=others')
            self.assertEqual(200, answer.status, answer.data)
            return answer.data

        def comment(path, token):
            reply = self.request('POST', path, {'text': 'A plain comment'}, token=token)
            self.assertEqual(201, reply.status, reply.data)
            return reply.data['comment']['id']

        baseline = fact()
        hidden_id = comment(hidden_path, self.tokens['cora'])
        alone = fact()
        self.assertEqual([alpha], alone['projects'])
        for field in ('fingerprint', 'triggers', 'comments'):
            self.assertEqual(baseline[field], alone[field])
        self.assertNotIn(hidden_id, json.dumps(alone))
        self.assertEqual(200, self.grant(agent_id, project=beta, token=self.admin).status)
        both = fact()
        self.assertEqual({visible: (alpha, 0), hidden: (beta, 1)},
                         {row['task']: (row['project'], row['newer_activity_by_others'])
                          for row in both['triggers']['awaiting-review']})
        self.assertEqual([(beta, hidden_id)], [(row['project'], row['comment']) for row in both['comments']])
        comment(self.base(visible) + '/comments', secret)
        comment(hidden_path, secret)
        after = fact()
        for field in ('fingerprint', 'triggers', 'comments'):
            self.assertEqual(both[field], after[field])
        self.assertEqual(200, self.grant(agent_id, project=beta, token=self.admin, method='DELETE').status)
        self.assertEqual(alone['fingerprint'], fact()['fingerprint'])

    def test_query_validation(self):
        self.assertEqual(200, self.grant().status)
        fingerprint = waiting.fingerprint([])
        for query in ('&since=bad', '&idle_minutes=0', '&idle_minutes=10081', '&idle_minutes=x',
                      '&since=' + fingerprint + '&since=' + fingerprint,
                      '&idle_minutes=', '&idle_minutes=1_5', '&idle_minutes=+15',
                      '&idle_minutes=%2015'):
            with self.subTest(query=query):
                refused = self.wait(query=query)
                self.assertEqual(400, refused.status, refused.data)
                self.assertIn('since' if 'since' in query else 'idle_minutes',
                              refused.data['error']['message'])
        for query in ('?form=', '?form=coordinator&form=worker'):
            with self.subTest(query=query):
                refused = self.request('GET', '/v1/agents/me/wait' + query, token=self.agent)
                self.assertEqual(400, refused.status, refused.data)
                self.assertIn('form', refused.data['error']['message'])
        self.assertEqual(400, self.request('GET', '/v1/agents/me/wait?form=other', token=self.agent).status)

    def test_canonical_authority_names_only_the_coordinator_wait_form(self):
        request = {'action': 'wait', 'project': self.project,
                   'args': ['--coordinator', '--idle-minutes', '15']}
        self.assertEqual(CAP_COORDINATE, http_authority.required_capability(request))
        for args in ([], ['--mine'], ['--worker']):
            self.assertIsNone(http_authority.required_capability(dict(request, args=args)))
        denied = http_authority.block_mismatch_denial(
            dict(request, authority={'project': self.project, 'capability': http_authority.CAP_READ}), object())
        self.assertEqual(403, denied['authority_status'])


def only_local_tests(cls):
    for base in cls.__mro__[1:]:
        for name in base.__dict__:
            if name.startswith('test_') and name not in cls.__dict__:
                setattr(cls, name, None)
    return cls


@only_local_tests
class NativeCoordinatorWaitTests(native.RealStackTests):
    def wait(self, since=None, comments=False):
        query = '/v1/agents/me/wait?form=coordinator'
        if comments:
            query += '&comments=others'
        if since is not None:
            query += '&since=' + since
        answer = self.request('GET', query, token=self.agent)
        self.assertEqual(200, answer.status, answer.data)
        return answer.data

    def enable_checkpoint_provenance(self):
        config = self.root / 'deployment.private.json'
        original = config.read_bytes()
        self.addCleanup(config.write_bytes, original)
        config.write_text(json.dumps(dict(json.loads(original), checkpoint_provenance_writes=True)),
                          encoding='utf-8')

    def checkpoint(self, task, token, **extra):
        base = self.tasks + '/' + task
        brief = self.request('GET', base + '/brief', token=token)
        self.assertEqual(200, brief.status, brief.data)
        payload = dict(schema_version=1, previous=(brief.data['checkpoint'] or {}).get('id'),
                       activity_cursor=brief.data['activity_cursor'], source_commit='', branch='',
                       intent='Implement', acceptance='Checks pass', summary='Await review',
                       next_action='Wait for the decision', open_items=[], resolved=[], **extra)
        reply = self.request('POST', base + '/checkpoints', payload, token=token)
        self.assertEqual(201, reply.status, reply.data)
        return reply.data

    def comment(self, task, token, text):
        reply = self.request('POST', self.tasks + '/' + task + '/comments', {'text': text}, token=token)
        self.assertEqual(201, reply.status, reply.data)
        return reply.data['comment']['id']

    def recommend(self, task, contribution):
        reply = self.request('POST', self.tasks + '/' + task + '/reviews', dict(
            operation='recommend', schema_version=1, operation_id='op-wait-recommend',
            contribution=contribution, commit=native.fixes.CONTRIBUTION['commit'], verdict='approve',
            summary='Checked the patch', items=[]), token=self.tokens['cora'])
        self.assertEqual(201, reply.status, reply.data)
        return reply.data['comment_id']

    def state_event(self, task, state, actor):
        reply = self.bd('set-state', task, 'wait-probe=' + state, '--reason', state, '--json', actor=actor)
        self.assertEqual(0, reply.returncode, reply.stderr)
        return next(row['id'] for row in self.export_rows()
                    if row['issue_type'] == 'event' and row['created_by'] == actor
                    and any(dep.get('depends_on_id') == task for dep in row.get('dependencies', [])))

    @staticmethod
    def review_trigger(wait, task):
        return next(row for row in wait['triggers']['awaiting-review'] if row['task'] == task)

    def test_other_recommendation_checkpoint_and_native_event_wake(self):
        self.assertEqual(200, self.grant().status)
        self.enable_checkpoint_provenance()
        task, contribution = self.deliver('drew')
        self.checkpoint(task, self.tokens['drew'])
        before = self.wait(comments=True)

        self.state_event(task, 'caller', self.agent_actor)
        quiet = self.wait(before['fingerprint'], comments=True)
        self.assertFalse(quiet['changed'])
        self.assertEqual(self.review_trigger(before, task), self.review_trigger(quiet, task))

        def check_wake(previous, after, pointer=None):
            self.assertTrue(after['changed'])
            old_row, row = self.review_trigger(previous, task), self.review_trigger(after, task)
            self.assertEqual(old_row['newer_activity_by_others'] + 1, row['newer_activity_by_others'])
            self.assertEqual('reviewer', row['next_actor'])
            old_pointers = {(p['task'], p['comment']) for p in previous['comments']}
            pointers = {(p['task'], p['comment']) for p in after['comments']}
            self.assertEqual({(task, pointer)} if pointer else set(), pointers - old_pointers)

        recommendation = self.recommend(task, contribution)
        recommended = self.wait(quiet['fingerprint'], comments=True)
        with self.subTest(write='recommendation'):
            check_wake(quiet, recommended, recommendation)
        checkpoint = self.checkpoint(task, self.tokens['cora'])
        checkpointed = self.wait(recommended['fingerprint'], comments=True)
        with self.subTest(write='checkpoint'):
            check_wake(recommended, checkpointed, checkpoint['comment_id'])
        self.state_event(task, 'other', self.ids['cora'])
        event = self.wait(checkpointed['fingerprint'], comments=True)
        with self.subTest(write='set-state'):
            check_wake(checkpointed, event)

    def test_callers_checkpoint_on_held_task_consumes_director_comment(self):
        self.assertEqual(200, self.grant().status)
        self.enable_checkpoint_provenance()
        self.tokens['agent'] = self.agent
        task, _ = self.deliver('agent')
        self.assertEqual(self.agent_actor, self.held(task)[1])
        self.comment(task, self.tokens['alex'], 'Please address this before review')
        before = self.wait(comments=True)
        self.assertEqual('assignee', self.review_trigger(before, task)['next_actor'])
        self.checkpoint(task, self.agent, lane_state={
            'schema_version': 1, 'task': task, 'state': 'working',
        })

        after = self.wait(before['fingerprint'], comments=True)
        default = self.wait()
        self.assertEqual('reviewer', self.review_trigger(default, task)['next_actor'])
        self.assertEqual('reviewer', self.review_trigger(after, task)['next_actor'])
        self.assertTrue(after['changed'])
        self.assertEqual(before['comments'], after['comments'])

    def test_opt_in_activity_boolean_marker_and_count_use_task_activity(self):
        self.assertEqual(200, self.grant().status)
        self.enable_checkpoint_provenance()
        task, contribution = self.deliver('drew')
        event = self.state_event(task, 'anchor', self.ids['cora'])
        self.checkpoint(task, self.tokens['drew'])
        before = self.wait(comments=True)
        row = self.review_trigger(before, task)
        self.assertIs(False, row['newer_activity'])
        self.assertEqual(0, row['newer_activity_by_others'])

        recommendation = self.recommend(task, contribution)
        after = self.wait(comments=True)
        row = self.review_trigger(after, task)
        with self.subTest(field='newer_activity'):
            self.assertIs(True, row['newer_activity'])
        with self.subTest(field='marker'):
            self.assertTrue(row['newer_activity_marker'].startswith(f'{task}-c{recommendation}:'), row)
        with self.subTest(field='other_count'):
            self.assertEqual(1, row['newer_activity_by_others'])
        self.assertEqual('reviewer', row['next_actor'])

        annotation = self.bd('comments', 'add', event, 'A contributor annotates the event', '--json',
                             actor=self.ids['casey'])
        self.assertEqual(0, annotation.returncode, annotation.stderr)
        quiet = self.wait(after['fingerprint'], comments=True)
        self.assertFalse(quiet['changed'])
        self.assertEqual(row, self.review_trigger(quiet, task))

        default = self.wait()
        self.assertEqual('reviewer', self.review_trigger(default, task)['next_actor'])
        annotation = self.bd('comments', 'add', event, 'A director asks the holder to check the event',
                             '--json', actor=self.ids['cora'])
        self.assertEqual(0, annotation.returncode, annotation.stderr)
        annotated = self.wait(after['fingerprint'], comments=True)
        default_annotated = self.wait(default['fingerprint'])
        updated = self.review_trigger(annotated, task)
        self.assertIs(True, default_annotated['changed'])
        self.assertEqual('assignee', self.review_trigger(default_annotated, task)['next_actor'])
        self.assertEqual('assignee', updated['next_actor'])
        self.assertIs(True, annotated['changed'])
        for field in ('newer_activity', 'newer_activity_by_others', 'newer_activity_marker'):
            self.assertEqual(row[field], updated[field], field)
        self.assertEqual(after['comments'], annotated['comments'])

    def same_cli_fact(self, comments=False):
        with mock.patch.object(self.backend, '_endpoint', wraps=self.backend._endpoint) as read:
            answer = self.wait(comments=comments)
        self.assertEqual(1, read.call_count)
        self.assertEqual('wait', read.call_args.args[0])
        args = ['--coordinator', '--idle-minutes', '15']
        if comments:
            args.append('--comments-others')
        cli = self.backend._checked(self.backend._endpoint(
            'wait', 'pp', self.agent_actor, args,
            authority=authority_request(self.service.authenticate(self.agent), 'pp', CAP_COORDINATE,
                                        now=self.service._expiry_now())), reading=True)
        self.assertEqual(cli['fingerprint'], answer['fingerprint'])
        self.assertEqual(cli['triggers'], answer['triggers'])
        if comments:
            self.assertEqual(cli['comments'], answer['comments'])
        return answer

    def assert_standalone_fact(self, expected, comments=False):
        standalone = self.tmp / 'standalone'
        standalone.mkdir(exist_ok=True)
        shipped = standalone / 'client.py'
        shutil.copyfile(KIT / 'client.py', shipped)
        # A local host invocation cannot claim a web actor. Give this read-only
        # fixture the same live credential descriptor the HTTP service supplies.
        authority = authority_request(self.service.authenticate(self.agent), 'pp', CAP_COORDINATE,
                                      now=self.service._expiry_now())
        canonical = [sys.executable, str(KIT / 'endpoint.py'), '--root', str(self.root),
                     '--authority-store', str(self.backend.authority_store),
                     '--authority-lock', str(self.backend.authority_lock),
                     '--service-namespace', self.backend.actor_namespace]
        binding = self.tmp / 'bind_wait.py'
        binding.write_text(
            'import json, subprocess, sys\n'
            'request = json.load(sys.stdin)\n'
            f"assert (request['action'], request['project'], request['actor']) == {('wait', 'pp', self.agent_actor)!r}\n"
            f"request['authority'] = {authority!r}\n"
            f'raise SystemExit(subprocess.run({canonical!r}, input=json.dumps(request), encoding="utf-8").returncode)\n',
            encoding='utf-8')
        config = standalone / 'config.json'
        config.write_text(json.dumps({'transport': 'local', 'python': sys.executable,
                                      'endpoint': str(binding), 'root': str(self.root)}),
                          encoding='utf-8')
        args = ['wait', '--coordinator', '--timeout', '0', '--fresh']
        if comments:
            args.append('--comments')
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        reply = subprocess.run([sys.executable, '-B', str(shipped), '--config', str(config),
                                '--project', 'pp', '--actor', self.agent_actor, '--', *args],
                               capture_output=True, text=True, encoding='utf-8', env=env, timeout=120)
        self.assertEqual(0, reply.returncode, reply.stderr or reply.stdout)
        actual = json.loads(reply.stdout)
        for name in ('fingerprint', 'triggers', 'comments'):
            self.assertEqual(expected.get(name), actual.get(name), name)

    def test_comment_scope_ignores_own_writes_on_native_review_and_lane_triggers(self):
        import lane_state
        from reserved_comments import DELEGATION_PREFIX

        self.assertEqual(200, self.grant().status)
        self.enable_checkpoint_provenance()
        task, contribution = self.deliver('drew')
        lane_task, delivered = self.deliver('casey')
        self.assertEqual(201, self.approve(self.agent, lane_task, delivered).status)
        owner = self.tokens['drew']

        def observation(name, result):
            row = next(r for r in result['triggers']['awaiting-review'] if r['task'] == task)
            lane = next((r for r in result['triggers']['checkpoint-to-coordinator']
                         if r['task'] == lane_task), {})
            keys = ('whose_move', 'next_actor', 'checkpoint_at', 'newer_activity_by_others', 'newer_activity_marker')
            data = {key: row.get(key) for key in keys}
            data.update(fingerprint=result['fingerprint'], lane_move=lane.get('whose_move'),
                        lane_next_actor=lane.get('next_actor'), pointers=[
                            r['comment'] for r in result['comments'] if r['task'] == task])
            print('NATIVE_COORDINATOR_SCOPE ' + json.dumps(dict(phase=name, **data), sort_keys=True), flush=True)
            return data

        holder_checkpoint = self.checkpoint(task, owner)
        before = observation('before', self.same_cli_fact(comments=True))
        self.assertEqual('coordinator', before['lane_next_actor'])
        self.assertCountEqual([contribution, holder_checkpoint['comment_id']], before['pointers'])
        default_before = self.same_cli_fact()
        for target in (task, lane_task):
            self.comment(target, self.agent, 'A note from this waiting coordinator')
        since = self.wait(before['fingerprint'], comments=True)
        own = observation('own-comment', since)
        default_own = self.same_cli_fact()
        self.checkpoint(task, self.agent)
        own_checkpoint = observation('own-checkpoint', self.same_cli_fact(comments=True))

        def stored_records(actor):
            for prefix in (lane_state.PREFIX, DELEGATION_PREFIX):
                result = self.bd('comments', 'add', task, prefix + '{}', '--json', actor=actor)
                self.assertEqual(0, result.returncode, result.stderr)

        stored_records(self.agent_actor)
        own_records = observation('own-stored-records', self.same_cli_fact(comments=True))
        stored_records(self.ids['cora'])
        other_records = observation('other-stored-records', self.same_cli_fact(comments=True))
        # A different actor on the same account is still another author.
        self.comment(task, self.tokens['cora'], 'The coordinator account speaks separately')
        self.comment(lane_task, self.tokens['cora'], 'The coordinator account writes here too')
        other_view = self.same_cli_fact(comments=True)
        other = observation('other-comment', other_view)
        self.assert_standalone_fact(other_view, comments=True)
        self.assert_standalone_fact(self.same_cli_fact())
        self.comment(task, self.agent, 'Another own note after the other comment')
        own_again = observation('own-after-other', self.same_cli_fact(comments=True))

        self.assertNotEqual(default_before['fingerprint'], default_own['fingerprint'])
        self.assertFalse(since['changed'])
        self.assertEqual(before['pointers'], own['pointers'])
        self.assertEqual(own_checkpoint, own_records)
        self.assertNotEqual(own_records['fingerprint'], other_records['fingerprint'])
        self.assertEqual(len(own_records['pointers']) + 1, len(other_records['pointers']))
        self.assertEqual(2, other_records['newer_activity_by_others'])
        self.assertEqual('reviewer', other_records['next_actor'])
        for label, earlier, later in (('own-comment', before, own), ('own-checkpoint', own, own_checkpoint),
                                      ('own-after-other', other, own_again)):
            with self.subTest(phase=label):
                for field in ('fingerprint', 'newer_activity_by_others', 'whose_move', 'next_actor',
                              'lane_move', 'lane_next_actor'):
                    self.assertEqual(earlier[field], later[field], field)
        self.assertNotEqual(other_records['fingerprint'], other['fingerprint'])
        self.assertEqual(len(other_records['pointers']) + 1, len(other['pointers']))
        self.assertEqual(3, other['newer_activity_by_others'])
        self.assertEqual('assignee', other['next_actor'])
        self.assertNotEqual('coordinator', other['lane_next_actor'])

    def test_native_triggers_cli_parity_own_progress_and_revocation(self):
        self.assertEqual(403, self.request('GET', '/v1/agents/me/wait?form=coordinator', token=self.agent).status)
        self.assertEqual(200, self.grant().status)
        initial = self.same_cli_fact()
        task = self.new('Worker needs coordinator')
        self.assertEqual(200, self.claim('casey', task).status)
        base = self.tasks + '/' + task
        history = self.request('GET', base + '/history', token=self.tokens['casey']).data
        cp = {'schema_version': 1, 'previous': None, 'activity_cursor': history['activity_cursor'],
              'source_commit': '', 'branch': '', 'intent': 'Implement', 'acceptance': 'Checks pass',
              'summary': 'Need feedback', 'next_action': 'Ask coordinator', 'open_items': [], 'resolved': [],
              'lane_state': {'schema_version': 1, 'task': task, 'state': 'waiting-on-coordinator',
                             'waiting_on': 'coordinator'}}
        saved = self.request('POST', base + '/checkpoints', cp, token=self.tokens['casey'])
        self.assertEqual(201, saved.status, saved.data)
        checkpoint = self.same_cli_fact()
        self.assertNotEqual(initial['fingerprint'], checkpoint['fingerprint'])
        self.assertIn(task, [row['task'] for row in checkpoint['triggers']['checkpoint-to-coordinator']])
        brief = self.request('GET', base + '/brief', token=self.tokens['casey']).data
        cp.update(previous=brief['checkpoint']['id'], activity_cursor=brief['activity_cursor'])
        cp['lane_state']['expect_by'] = '2000-01-01T00:00:00+00:00'
        self.assertEqual(201, self.request('POST', base + '/checkpoints', cp,
                                          token=self.tokens['casey']).status)
        quiet = self.same_cli_fact()
        self.assertNotEqual(checkpoint['fingerprint'], quiet['fingerprint'])
        self.assertTrue(any('expect_by_passed' in row['flags']
                            for row in quiet['triggers']['lane-quiet']))
        # Own progress on an untriggered task never enters the coordinator fact.
        own = self.new('Coordinator own progress')
        self.assertEqual(200, self.claim('cora', own).status)
        before = self.same_cli_fact()
        self.assertEqual(201, self.request('POST', self.tasks + '/' + own + '/comments',
                                         {'text': 'Own progress'}, token=self.agent).status)
        self.assertEqual(before['fingerprint'], self.same_cli_fact()['fingerprint'])
        delivered_task, contribution = self.deliver('drew')
        delivered = self.same_cli_fact()
        self.assertNotEqual(before['fingerprint'], delivered['fingerprint'])
        self.assertIn(delivered_task, [row['task'] for row in delivered['triggers']['awaiting-review']])
        self.assertEqual(201, self.approve(self.agent, delivered_task, contribution).status)
        approved = self.same_cli_fact()
        self.assertNotEqual(delivered['fingerprint'], approved['fingerprint'])
        self.assertIn(delivered_task, [row['task'] for row in approved['triggers']['awaiting-integration']])
        self.assertIs(False, self.wait(approved['fingerprint'])['changed'])
        principal = self.service.authenticate(self.agent)
        self.assertEqual(200, self.grant('DELETE').status)
        self.assertEqual(403, self.request('GET', '/v1/agents/me/wait?form=coordinator', token=self.agent).status)
        # Bypassing the route's check cannot reuse a stale authority descriptor.
        with self.assertRaises(HttpError) as denied:
            self.backend.coordinator_wait('pp', principal, 15)
        self.assertEqual(403, denied.exception.status)
