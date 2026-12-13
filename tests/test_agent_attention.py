"""Agent attention reports the agent's own states on BOTH backends (kittrial-5bb.114).

On the endpoint backend ``GET /v1/agents/me/next`` read the ``bd list`` snapshot, whose
rows carry no review state and no checkpoint, so an agent with changes requested was told
there was nothing to do. These tests drive the trial's sequence over the strict canonical
stub (the real ``work.queue``, ``review_workflow`` and ``briefing``) and, in a shorter
form, over the in-process backend.
"""
import http.client
import json
import os
import secrets
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import claim_limit
import http_service
import test_http_agents
import test_http_proposals
import test_http_review_fixes as fixes
import review_state
import work

COMMIT2 = 'd' * 40


def kinds(data):
    return [(action['kind'], action['task']) for action in data['next_actions']]


class CredentialStore(dict):
    scans = 0

    def values(self):
        self.scans += 1
        return super().values()

    def items(self):
        self.scans += 1
        return super().items()


class EndpointAttentionTests(fixes.EndpointCase):
    """The web service on the endpoint backend, with a personal agent."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.project = self.create_project(self.admin, 'Alpha')
        self.people = {}
        for name, role in (('alex', 'contributor'), ('blair', 'owner')):
            user_id = self.create_account(self.admin, name, name + '-password-1')
            added = self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, user_id), {'role': role},
                                 token=self.admin)
            self.assertIn(added.status, (200, 201), added.data)
            self.people[name] = self.login(name, name + '-password-1')[0]
        # These tests drive an agent holding several tasks at once; the per-agent claim
        # limit (kittrial-5bb.276) is exercised in tests/test_claim_limit.py, so this
        # fixture sets one wide enough not to change what is under test here.
        made = self.request('POST', '/v1/agents', {'name': 'Kestrel', 'working_directory': '/home/alex/kestrel',
                                                   'projects': [self.project], 'claim_limit': claim_limit.LIMIT_MAX},
                            token=self.people['alex'])
        self.assertEqual(201, made.status, made.data)
        self.agent_id, self.secret = made.data['agent']['id'], made.data['credential']['secret']
        self.tasks = [self.create_task(self.people['blair'], self.project, 'task %d' % index).data['id']
                      for index in range(4)]
        self.calls = []
        run = self.backend._run

        def recording(action, project_id, actor, args, *rest, **kwargs):
            self.calls.append((action, list(args)))
            return run(action, project_id, actor, args, *rest, **kwargs)
        self.backend._run = recording

    def base(self, task):
        return '/v1/projects/%s/tasks/%s' % (self.project, task)

    def next(self, token=None):
        answer = self.request('GET', '/v1/agents/me/next', token=token or self.secret)
        self.assertEqual(200, answer.status, answer.data)
        return answer.data

    def claim(self, task):
        self.assertEqual(200, self.request('POST', self.base(task) + '/claim', {}, token=self.secret).status)

    def review(self, token, task, operation, **fields):
        body = {'operation': operation, 'schema_version': 1, 'operation_id': 'op-' + secrets.token_hex(6)}
        body.update(fields)
        answer = self.request('POST', self.base(task) + '/reviews', body, token=token)
        self.assertEqual(201, answer.status, answer.data)
        return answer.data.get('comment_id') or (answer.data.get('contribution') or {}).get('comment_id')

    def contribute(self, task, commit=fixes.COMMIT):
        return self.review(self.secret, task, 'contribute', previous=None, **dict(fixes.CONTRIBUTION, commit=commit))

    def checkpoint(self, task, open_items):
        history = self.request('GET', self.base(task) + '/history?limit=5', token=self.secret).data
        answer = self.request('POST', self.base(task) + '/checkpoints', {
            'schema_version': 1, 'previous': None, 'activity_cursor': history['activity_cursor'],
            'source_commit': '', 'branch': '', 'intent': 'do the task', 'acceptance': 'the checks pass',
            'summary': 'stopped', 'next_action': 'wait for the key', 'open_items': open_items, 'resolved': []},
            token=self.secret)
        self.assertEqual(201, answer.status, answer.data)

    def native(self, actor):
        return test_http_proposals.stub_module().Canonical(self.canonical_root, self.project, actor=actor).run

    def test_the_trial_sequence_reports_every_own_state_in_order(self):
        first, second, third, spare = self.tasks
        idle = self.next()
        self.assertEqual((idle['attention']['state'], idle['attention']['counts']['claimable']), ('idle', 4))
        self.assertEqual({kind for kind, _ in kinds(idle)}, {'claimable-task'})

        # Claimed and not delivered: each is the agent's own work, ahead of claimable work.
        for task in (first, second, third):
            self.claim(task)
        data = self.next()
        self.assertEqual(kinds(data), [('in-progress', task) for task in sorted((first, second, third))]
                         + [('claimable-task', spare)])
        counts = data['attention']['counts']
        self.assertEqual((counts['claimed'], counts['in_progress'], counts['claimable'], counts['changes_requested'],
                          counts['awaiting_review'], counts['blocked'], counts['awaiting_integration']),
                         (3, 3, 1, 0, 0, 0, 0))
        self.assertEqual(data['attention']['state'], 'working')
        self.assertEqual([action['priority'] for action in data['next_actions']], [3, 3, 3, 4])

        # A contribution waits for a reviewer: counted, and listed LAST (the agent cannot move it).
        contribution = self.contribute(first)
        data = self.next()
        self.assertEqual(kinds(data), [('in-progress', task) for task in sorted((second, third))]
                         + [('claimable-task', spare), ('awaiting-review', first)])
        self.assertEqual((data['attention']['counts']['awaiting_review'], data['attention']['counts']['in_progress']),
                         (1, 2))

        # The reviewer requests changes, two items: the agent is told, first, with the request id.
        request = self.review(self.people['blair'], first, 'request-changes', previous=contribution,
                              contribution=contribution,
                              items=[{'id': 'tests', 'text': 'Add a test.'}, {'id': 'docs', 'text': 'Say why.'}])
        data = self.next()
        self.assertEqual(kinds(data)[0], ('changes-requested', first))
        action = data['next_actions'][0]
        self.assertEqual((action['priority'], action['requests'], action['review_state']),
                         (1, [request], 'changes-requested'))
        # kittrial-5bb.249: the next-actions answer carries the same move sentence as the
        # canonical `work --mine` row, so an agent is never left to read a state alone.
        self.assertEqual(action['whose_move'], 'you')
        route = '/v1/projects/%s/tasks/%s/brief' % (self.project, first)
        self.assertEqual(action['next'],
                         'This is your work now: 2 outstanding review items. Read `%s` and respond '
                         'to each item; where an item needs a code change, deliver a new commit '
                         'that supersedes this contribution; the same commit is refused. '
                         'Open: tests, docs of request %s. Answer each with a respond record '
                         '(POST `%s/reviews`, operation respond).' % (route, request, route[:-len('/brief')]))
        self.assertEqual((data['attention']['state'], data['attention']['counts']['changes_requested'],
                          data['attention']['counts']['awaiting_review']), ('changes-requested', 1, 0))
        self.assertIn('1 contribution(s) have changes requested', data['attention']['summary'])
        # The task list route agrees (it always did; the attention read is what was wrong).
        listed = {task['id']: task['review_state'] for task in
                  self.request('GET', '/v1/projects/%s/tasks' % self.project, token=self.secret).data['items']}
        self.assertEqual(listed[first], 'changes-requested')

        # A checkpoint that names a blocker: blocked, second, with when and whether anything is newer.
        self.checkpoint(second, [{'id': 'key', 'kind': 'blocker', 'text': 'No key for the registry.',
                                  'source': 'the build log'}])
        data = self.next()
        self.assertEqual(kinds(data), [('changes-requested', first), ('blocked', second), ('in-progress', third),
                                       ('claimable-task', spare)])
        blocked = data['next_actions'][1]
        self.assertEqual((blocked['priority'], blocked['open_items'], blocked['newer_activity']), (2, 1, False))
        self.assertTrue(blocked['blocked_since'])
        self.assertEqual((data['attention']['counts']['blocked'], data['attention']['counts']['in_progress']), (1, 1))
        # Somebody answers on the task: the blocked task now has something new.
        self.native('blair')(['comments', 'add', second, 'The key is in the vault now.'])
        blocked = self.next()['next_actions'][1]
        self.assertEqual((blocked['kind'], blocked['newer_activity']), ('blocked', True))

        # Approved and waiting for integration: counted, listed last, nothing for the agent to do.
        delivered = self.contribute(third, commit=COMMIT2)
        self.review(self.people['blair'], third, 'approve', previous=delivered, contribution=delivered,
                    summary='accepted')
        data = self.next()
        self.assertEqual(kinds(data), [('changes-requested', first), ('blocked', second), ('claimable-task', spare),
                                       ('awaiting-integration', third)])
        self.assertEqual((data['attention']['counts']['awaiting_integration'], data['attention']['counts']['claimed']),
                         (1, 3))
        self.assertEqual(data['next_actions'][-1]['priority'], 5)

        # With the request answered and the blocker resolved only waiting work is left.
        self.review(self.secret, first, 'respond', previous=request, contribution=contribution,
                    resolutions=[{'request': request, 'item': 'tests', 'reason': 'added', 'evidence': 'commit'},
                                 {'request': request, 'item': 'docs', 'reason': 'said', 'evidence': 'commit'}])
        data = self.next()
        self.assertEqual((data['attention']['state'], kinds(data)[0]), ('blocked', ('blocked', second)))
        self.assertEqual(sorted(kinds(data)[-2:]), [('awaiting-integration', third), ('awaiting-review', first)])
        self.assertEqual([action['priority'] for action in data['next_actions']], [2, 4, 5, 5])

    def test_an_assigned_untouched_task_is_offered_as_the_agents_own_move(self):
        """kittrial-5bb.288: a task assigned to the agent that it never touched is offered.

        It is kind ``in-progress`` (the agent's own undelivered work), it carries the
        same move reading as the canonical ``work --owner ACTOR`` row in the same words,
        and the "cannot be told" sentence is gone for that case.
        """
        task = self.tasks[0]
        self.claim(task)                          # the claim sets the agent's actor as assignee
        actor = self.next()['agent']['actor']
        data = self.next()
        action = next(item for item in data['next_actions'] if item['task'] == task)
        self.assertEqual(action['kind'], 'in-progress')
        self.assertEqual(action['whose_move'], 'you')
        self.assertNotIn(work.UNKNOWN_MOVE_TEXT, action['next'])
        self.assertIn('no contribution has been delivered yet', action['next'])
        # The words are the canonical work row's, with only the way back changed to the
        # brief route a web agent can actually open.
        row = next(r for r in work.queue(self.canonical_rows(), actor, ['--mine'])['items']
                   if r['task'] == task)
        route = '/v1/projects/%s/tasks/%s/brief' % (self.project, task)
        self.assertEqual(action['whose_move'], row['whose_move'])
        self.assertEqual(action['next'].replace('`%s`' % route, '`review %s`' % task), row['next'])

    def test_the_move_rides_the_agents_own_actions_and_comes_from_the_one_queue_helper(self):
        """Item 2b: the two answers cannot disagree, so the fields are restricted.

        The move rides the kinds whose mover IS the agent: `changes-requested` (a
        revision is owed) and, since kittrial-5bb.288, `in-progress` (assigned or
        claimed and not delivered yet). Every other kind has a mover who is not the
        agent (an operator reconciles a review error or an unreadable checkpoint; a
        reviewer or the coordinator holds awaiting work), so it carries neither field:
        kind `checkpoint-error` can no longer pair `who: operator` with
        `whose_move: you`, and kind `blocked` no longer contradicts the queue's own sentence.
        Where a kind DOES carry the move, the words are the canonical work ROW's, compared
        against that row rather than against a second call to the helper (kittrial-5bb.253 item 1).
        """
        first, second, third, spare = self.tasks
        for task in (first, second, third):
            self.claim(task)
        self.checkpoint(second, [{'id': 'key', 'kind': 'blocker', 'text': 'No key.',
                                  'source': 'the build log'}])
        contribution = self.contribute(first)
        # A malformed chain: kind review-error, whose action owner is an operator.
        self.native('blair')(['comments', 'add', third, 'Kind: contribution-review-v1\n{}'])
        data = self.next()
        kinds_seen = {action['kind'] for action in data['next_actions']}
        self.assertIn('blocked', kinds_seen)
        self.assertIn('review-error', kinds_seen)
        self.assertNotIn('changes-requested', kinds_seen)
        for action in data['next_actions']:
            if action['kind'] in ('changes-requested', 'in-progress'):
                self.assertIn('whose_move', action)
            else:
                with self.subTest(kind=action['kind']):
                    self.assertNotIn('whose_move', action)
                    self.assertNotIn('next', action)
        request = self.review(self.people['blair'], first, 'request-changes', previous=contribution,
                              contribution=contribution, items=[{'id': 'tests', 'text': 'Add a test.'}])
        self.assertTrue(request)
        data = self.next()
        actor = data['agent']['actor']
        action = next(item for item in data['next_actions'] if item['kind'] == 'changes-requested')
        # The words are the canonical work ROW's, not a second call to the helper
        # (kittrial-5bb.253 item 1); the only deliberate difference is the way back, which is
        # this task's brief route for a web agent instead of the client command.
        row = next(r for r in work.queue(self.canonical_rows(), actor, ['--mine'])['items']
                   if r['task'] == first)
        route = '/v1/projects/%s/tasks/%s/brief' % (self.project, first)
        self.assertEqual(action['whose_move'], row['whose_move'])
        # The second deliberate difference (kittrial-5bb.431): an open item is answered by
        # the respond record at this task's route, never the client command.
        web_way = review_state.respond_way(first, route[:-len('/brief')])
        self.assertIn(web_way, action['next'])
        self.assertEqual(action['next'].replace('`%s`' % route, '`review %s`' % first)
                         .replace(web_way, review_state.respond_way(first)), row['next'])
        for other in data['next_actions']:
            if other['kind'] not in ('changes-requested', 'in-progress'):
                with self.subTest(kind=other['kind']):
                    self.assertNotIn('whose_move', other)
                    self.assertNotIn('next', other)

    def test_the_web_answer_matches_the_work_row_after_a_superseding_redelivery(self):
        """kittrial-5bb.253 item 1: the row's redelivered fact reaches the next-actions answer.

        After a revision that supersedes the contribution the open items were filed on, the
        web answer must owe only the responses, exactly as the work ROW over the same rows
        does; comparing with the row (not with a second ``review_move`` call) is the point.
        """
        first = self.tasks[0]
        actor = self.next()['agent']['actor']
        self.claim(first)
        contribution = self.contribute(first)
        request = self.review(self.people['blair'], first, 'request-changes', previous=contribution,
                              contribution=contribution, items=[{'id': 'tests', 'text': 'Add a test.'}])
        self.review(self.secret, first, 'contribute', previous=request,
                    **dict(fixes.CONTRIBUTION, commit=COMMIT2, supersedes=contribution))
        action = next(a for a in self.next()['next_actions'] if a['task'] == first)
        row = next(r for r in work.queue(self.canonical_rows(), actor, ['--mine'])['items']
                   if r['task'] == first)
        self.assertTrue(row['redelivered'])
        route = '/v1/projects/%s/tasks/%s/brief' % (self.project, first)
        self.assertEqual(action['whose_move'], row['whose_move'])
        # The second deliberate difference (kittrial-5bb.431): an open item is answered by
        # the respond record at this task's route, never the client command.
        web_way = review_state.respond_way(first, route[:-len('/brief')])
        self.assertIn(web_way, action['next'])
        self.assertEqual(action['next'].replace('`%s`' % route, '`review %s`' % first)
                         .replace(web_way, review_state.respond_way(first)), row['next'])
        for sentence in (action['next'], row['next']):
            with self.subTest(sentence=sentence):
                self.assertIn('has already been delivered', sentence)
                self.assertNotIn('deliver a new commit that supersedes', sentence)
        # The web agent is given the write route as well, not only the client command's absence.
        self.assertTrue(action['links']['reviews'].endswith('/reviews'))

    def test_one_unfiltered_work_read_supplies_own_and_claimable_tasks(self):
        self.claim(self.tasks[0])
        actor = self.next()['agent']['actor']
        self.calls.clear()
        self.next()
        self.assertEqual(len(self.calls),1,self.calls)
        self.assertEqual(self.calls[0][0],'work')
        self.assertNotIn('--owner',self.calls[0][1])
        self.assertEqual(self.calls[0][1],['--whole','--offset','0','--json'])   # one read (kittrial-5bb.592 r4)

    def test_attention_pages_over_100_owned_tasks_and_reports_page_bound(self):
        actor = self.next()['agent']['actor']
        rows = [dict(task='owned-%03d' % i, title='owned', owner=actor,
                     status='in_progress', review_state='none', open_items=0)
                for i in range(130)]
        # Feedback beyond the first page must affect the aggregate even when the
        # returned action list is capped. These are canonical work page fixtures.
        rows[-1].update(review_state='changes-requested', contribution_id='delivery',
                        pending_change_requests=['request'], pending_review_items=1)
        calls = []

        def paged(action, project, reader, args, *rest, **kwargs):
            self.assertEqual(action, 'work')
            offset = int(args[args.index('--offset') + 1])
            calls.append((offset,'--owner' in args))
            size = 1000 if '--whole' in args else int(args[args.index('--limit') + 1])
            return {'items': rows[offset:offset + size],
                    'next_offset': offset + size if offset + size < len(rows) else None}

        with patch.object(self.backend, '_run', side_effect=paged):
            data = self.next()
            self.assertEqual(calls, [(0,False)])   # one read; two 100-row pages before kittrial-5bb.592 r4
            self.assertEqual(data['attention']['counts']['claimed'], 130)
            self.assertEqual(data['attention']['counts']['changes_requested'], 1)
            self.assertEqual(kinds(data)[0], ('changes-requested', 'owned-129'))
            self.assertTrue(data['attention']['truncated'])
            calls.clear()
            with patch.object(self.backend, 'QUEUE_MAX_PAGES', 1):
                bounded = self.next()
            self.assertEqual(calls, [(0,False),(0,True)])
            self.assertEqual(bounded['attention']['counts']['claimed'], 100)
            self.assertTrue(bounded['attention']['truncated'])
            self.assertTrue(bounded['attention']['snapshot_truncated'])
            self.assertTrue(bounded['attention']['own_tasks_truncated'])
            self.assertTrue(bounded['attention']['actions_truncated'])
            self.assertIn('at least 100 claimed', bounded['attention']['summary'])

    def test_claimable_work_bounds_the_suggestion_list_at_the_page_cap(self):
        """kittrial-5bb.6 item 4: the claimable SUGGESTION list stays capped.

        The fixture puts the row the cap drops FIRST in the action sort order (it is a
        ``none``-state row with the smallest task id, while the queue order puts every
        ``awaiting-review`` row before it), so an implementation that collects past the
        cap offers a task the bounded list must not (the
        ``http-claimable-bound-removed`` mutant).
        """
        rows = [dict(task='claim-%03d' % (900 - i), title='claimable', status='open',
                     review_state='awaiting-review', claimable=True, open_items=0)
                for i in range(http_service.AGENT_CLAIMABLE_LIMIT)]
        rows.append(dict(task='claim-000', title='claimable', status='open',
                         review_state='none', claimable=True, open_items=0))

        def paged(action, project, reader, args, *rest, **kwargs):
            self.assertEqual(action, 'work')
            offset = int(args[args.index('--offset') + 1])
            size = 1000 if '--whole' in args else int(args[args.index('--limit') + 1])
            return {'items': rows[offset:offset + size],
                    'next_offset': offset + size if offset + size < len(rows) else None}

        with patch.object(self.backend, '_run', side_effect=paged):
            data = self.next()
        offered = [task for kind, task in kinds(data) if kind == 'claimable-task']
        self.assertEqual(data['attention']['counts']['claimable'],
                         http_service.AGENT_CLAIMABLE_LIMIT + 1)
        self.assertNotIn('claim-000', offered)
        self.assertTrue(offered)
        self.assertLessEqual(set(offered), {'claim-%03d' % i for i in range(800, 901)})
        self.assertTrue(data['attention']['actions_truncated'])

    def test_endpoint_backend_carries_the_rows_own_claimable_answer(self):
        """The canonical row's ``claimable`` is passed through, not recomputed here.

        An open, unassigned task the shared rule excludes (an epic) must come back
        ``claimable: false`` instead of falling back to "open and unassigned" (the
        ``endpoint-backend-ignores-row-claimable`` mutant).
        """
        rows = [dict(task='t-epic', title='an epic', status='open', review_state='none',
                     claimable=False, issue_type='epic', open_items=0),
                dict(task='t-free', title='free work', status='open', review_state='none',
                     claimable=True, issue_type='task', open_items=0)]

        def paged(action, project, reader, args, *rest, **kwargs):
            offset = int(args[args.index('--offset') + 1]) if '--offset' in args else 0
            return {'items': rows[offset:offset + 100], 'next_offset': None}

        with patch.object(self.backend, '_run', side_effect=paged):
            read = self.backend.review_queue(self.project)
        by_id = {item['id']: item['claimable'] for item in read['items']}
        self.assertEqual(by_id.get('t-epic'), False)
        self.assertEqual(by_id.get('t-free'), True)

    def test_conflicting_checkpoint_history_keeps_unknown_and_operator_action(self):
        task=self.tasks[0];self.claim(task)
        self.checkpoint(task,[])
        run=self.native('blair');comments=json.loads(run(['comments',task,'--json']))
        cp=next(c for c in comments if c['text'].startswith('Kind: task-checkpoint-v1\n'))
        # A second valid root is an unreadable branch, not a claim of zero blockers.
        run(['comments','add',task,cp['text']])
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertEqual((action['kind'],action['open_items'],action['who']),('checkpoint-error',None,'operator'))

    def test_closed_delivered_task_disappears_from_attention(self):
        task=self.tasks[0];self.claim(task);self.contribute(task)
        self.native('blair')(['update',task,'--status','closed'])
        data=self.next()
        self.assertNotIn(task,[x['task'] for x in data['next_actions']])
        self.assertEqual(data['attention']['counts']['claimed'],0)

    def test_closed_approved_task_leaves_queue_my_work_and_agent_actions(self):
        task=self.tasks[0];self.claim(task);delivery=self.contribute(task)
        self.review(self.people['blair'],task,'approve',previous=delivery,contribution=delivery,summary='Reviewed')
        self.assertIn(('awaiting-integration',task),kinds(self.next()))
        before=json.loads(self.native('blair')(['comments',task,'--json']))
        self.native('blair')(['update',task,'--status','closed'])
        for route in ('/queue',):
            result=self.request('GET','/v1/projects/'+self.project+route,token=self.secret)
            self.assertEqual(result.status,200,result.data)
            self.assertNotIn(task,[x['id'] for x in result.data['items']])
        mine=self.request('GET','/v1/me/work',token=self.people['blair'])
        self.assertEqual(mine.status,200,mine.data)
        self.assertNotIn(task,[x['id'] for x in mine.data['assigned']+mine.data['to_review']])
        data=self.next();self.assertNotIn(task,[x['task'] for x in data['next_actions']])
        self.assertEqual(data['attention']['counts']['awaiting_integration'],0)
        read=self.request('GET',self.base(task)+'/brief',token=self.secret)
        self.assertEqual(read.status,200,read.data)
        self.assertEqual(read.data['review']['state'],'awaiting-integration')
        self.assertEqual(json.loads(self.native('blair')(['comments',task,'--json'])),before)

    @patch.dict(os.environ, {'PYTHONUTF8': '1'})
    def test_newer_plain_coordinator_comments_count_in_all_review_states(self):
        blocked, working, delivered, approved = self.tasks
        for task in self.tasks:
            self.claim(task)
            self.checkpoint(task, [dict(id='wait', kind='blocker', text='Await plan review.', source='plan')]
                            if task == blocked else [])
        self.contribute(delivered)
        contribution = self.contribute(approved)
        self.review(self.people['blair'], approved, 'approve', previous=contribution,
                    contribution=contribution, summary='Accepted')
        owner_actor = next(uid for uid, user in self.service.state['users'].items()
                           if user.get('username') == 'blair')
        for task in self.tasks:
            self.native(owner_actor)(['comments', 'add', task, 'New direction after the checkpoint.'])
        data = self.next()
        self.assertEqual(data['attention']['counts']['newer_activity'], 4)
        actions = {x['task']: x for x in data['next_actions']}
        self.assertTrue(actions[blocked]['newer_activity'])
        self.assertTrue(actions[working]['newer_activity'])
        for task in (delivered, approved):
            self.assertTrue(actions[task]['newer_activity'])
            self.assertEqual(actions[task]['kind'], 'new-comments')
        # Authorized briefs carry the same newer plain coordinator comments.
        for task in (delivered, approved):
            brief = self.request('GET', self.base(task)+'/brief', token=self.secret)
            self.assertEqual(brief.status, 200, brief.data)
            self.assertTrue(brief.data['checkpoint']['newer_activity'])

    def test_own_records_stay_quiet_but_other_actor_comment_wakes(self):
        task=self.tasks[0];self.claim(task)
        self.checkpoint(task,[dict(id='q',kind='blocker',text='Need a key.',source='build')])
        actor=self.next()['agent']['actor']
        self.native(actor)(['comments','add',task,'Own progress.'])
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertFalse(action['newer_activity'])
        self.native('blair')(['comments','add',task,'Here is the key.'])
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertTrue(action['newer_activity'])

    def test_the_held_action_and_the_wait_row_carry_the_marker_and_its_counts(self):
        """kittrial-5bb.351: the same newer-activity read rides next and wait."""
        task=self.tasks[0];self.claim(task)
        self.checkpoint(task,[])
        self.native('blair')(['comments','add',task,'First direction after the checkpoint.'])
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertEqual(action['kind'],'in-progress')
        self.assertTrue(action['newer_activity'])
        for name in ('newer_activity_marker','newer_activity_fields','newer_activity_by_others','newer_activity_own',
                     'newer_activity_coverage','unresolved_directions'):
            self.assertIn(name,action)
        self.assertEqual(action['newer_activity_by_others'],1)
        self.assertEqual(action['newer_activity_coverage'],'timestamp')
        # This installation has provenance writes off, so the checkpoint is read by the
        # timestamp rule (kittrial-5bb.367): the marker names the newest other-party
        # entry, and `timestamp` coverage says an older edit can be missed.
        self.assertTrue(action['newer_activity_marker'].startswith(task + '-c'),
                        action['newer_activity_marker'])
        wait=self.request('GET','/v1/agents/me/wait',token=self.secret)
        self.assertEqual(200,wait.status,wait.data)
        row=next(x for x in wait.data['items'] if x['task']==task)
        self.assertTrue(row['newer_activity_marker'].startswith(task + '-c'),
                        row['newer_activity_marker'])
        self.assertEqual(row['newer_activity_by_others'],1)
        self.assertEqual(row['newer_activity_own'],0)
        self.assertEqual(row['newer_activity_coverage'],'timestamp')
        # The stub counts the one other-party comment as a direction (its work path
        # defaults provenance writes on); the exact count is not what this pins.
        self.assertIsInstance(row['unresolved_directions'],int)
        self.assertGreaterEqual(row['unresolved_directions'],0)

    @patch.dict(os.environ, {'PYTHONUTF8': '1'})
    def test_in_progress_activity_and_web_summary_are_read_only(self):
        task = self.tasks[0]; self.claim(task)
        self.assertIsNone(next(x for x in self.next()['next_actions'] if x['task'] == task)['newer_activity'])
        self.assertIsNone(self.request('GET', self.base(task) + '/brief', token=self.secret).data['newer'])
        self.checkpoint(task, [])
        actor = self.next()['agent']['actor']
        self.native(actor)(['comments', 'add', task, 'Own progress.'])
        action = next(x for x in self.next()['next_actions'] if x['task'] == task)
        self.assertEqual((action['kind'], action['newer_activity']), ('in-progress', False))
        self.native('blair')(['comments', 'add', task, '<script>read this</script>\u0085second line'])
        canonical_before = (self.canonical_root / 'canonical.json').read_bytes()
        for _ in range(2):
            action = next(x for x in self.next()['next_actions'] if x['task'] == task)
            self.assertEqual((action['kind'], action['priority'], action['newer_activity']), ('in-progress', 3, True))
            self.assertEqual(self.base(task), action['links']['task'])
            web = self.request('GET', action['links']['brief'], token=self.secret)
            self.assertEqual(200, web.status, web.data)
            summary = web.data['newer']
            self.assertGreaterEqual(summary['own_count'], 1)
            self.assertGreaterEqual(summary['other_count'], 1)
            self.assertEqual(summary['coverage'], 'timestamp')  # the checkpoint predates per-entry digests
            self.assertLessEqual(len(summary['entries']), 5)
            self.assertIn('Reading clears nothing', summary['note'])
            self.assertEqual(action['links']['history'], summary['history'])
            self.assertNotIn('history_new', summary)
            self.assertNotIn('verify', summary)
            history = self.request('GET', summary['history'], token=self.secret)
            self.assertEqual(200, history.status, history.data)
        self.assertEqual(canonical_before, (self.canonical_root / 'canonical.json').read_bytes())

    @patch.dict(os.environ, {'PYTHONUTF8': '1'})
    def test_canonical_newer_omissions_and_unknown_are_preserved(self):
        task = self.tasks[0]; self.claim(task); self.checkpoint(task, [])
        for i in range(9):
            self.native('blair')(['comments', 'add', task, 'Direction %d' % i])
        canonical = self.backend._run('brief', self.project, 'reader', [task, '--json'])
        summary = self.request('GET', self.base(task) + '/brief', token=self.secret).data['newer']
        for key, value in canonical['newer'].items():
            if key not in ('history', 'history_new', 'verify', 'note'):
                self.assertEqual(summary[key], value)
        self.assertGreater(summary['omitted'], 0)
        self.assertEqual(len(summary['entries']), 5)
        self.assertEqual(summary['coverage'], 'timestamp')
        run = self.backend._run
        for value in (None, {'coverage': 'windowed', 'own_count': 0, 'other_count': None,
                            'entries': [], 'omitted': 13, 'unverified_count': 19}):
            def bounded(action, *args, **kwargs):
                data = run(action, *args, **kwargs)
                return dict(data, newer=value) if action == 'brief' else data
            with patch.object(self.backend, '_run', side_effect=bounded):
                mapped = self.request('GET', self.base(task) + '/brief', token=self.secret).data['newer']
                if value is None:
                    self.assertIsNone(mapped)
                else:
                    for key, item in value.items():
                        self.assertEqual(mapped[key], item)

    def test_malformed_review_reports_operator_action_instead_of_empty_work(self):
        task=self.tasks[0];self.claim(task)
        self.native('blair')(['comments','add',task,'Kind: contribution-review-v1\n{'])
        data=self.next()
        action=next(x for x in data['next_actions'] if x['task']==task)
        self.assertEqual((action['kind'],action['review_state'],action['who']),('review-error','error','operator'))
        self.assertIn('reconcile',action['reason'])
        self.assertEqual((data['attention']['counts']['claimed'],data['attention']['counts']['in_progress']),(1,0))

    def test_redelivery_does_not_answer_a_review_request(self):
        task=self.tasks[0];self.claim(task);old=self.contribute(task)
        request=self.review(self.people['blair'],task,'request-changes',previous=old,contribution=old,
                            items=[{'id':'fix','text':'Fix this.'}])
        new=self.review(self.secret,task,'contribute',previous=request,
                        **dict(fixes.CONTRIBUTION,commit=COMMIT2,supersedes=old))
        data=self.next();action=next(x for x in data['next_actions'] if x['task']==task)
        self.assertEqual((action['kind'],action['requests']),('changes-requested',[request]))
        self.review(self.secret,task,'respond',previous=new,contribution=new,
                    resolutions=[{'request':request,'item':'fix','reason':'Fixed.','evidence':COMMIT2}])
        self.assertIn(('awaiting-review',task),kinds(self.next()))

    def test_the_owners_list_reads_each_project_once_for_all_its_agents(self):
        for name in ('Merlin', 'Osprey'):
            made = self.request('POST', '/v1/agents', {'name': name, 'working_directory': '/home/alex/' + name,
                                                       'projects': [self.project]}, token=self.people['alex'])
            self.assertEqual(201, made.status, made.data)
        self.claim(self.tasks[0])
        self.calls.clear()
        listing = self.request('GET', '/v1/agents', token=self.people['alex'])
        self.assertEqual((200, 3), (listing.status, listing.data['total']))
        work = [args for action, args in self.calls if action == 'work']
        self.assertEqual(len(work), 1, self.calls)
        self.assertNotIn('--owner', work[0])
        # My work asks for the queue itself; the agent prompts in it cost no further work read.
        self.calls.clear()
        self.assertEqual(200, self.request('GET', '/v1/me/work', token=self.people['alex']).status)
        self.assertEqual(len([args for action, args in self.calls if action == 'work']), 1, self.calls)
        states = {item['name']: (item['attention']['state'], item['attention']['counts']['in_progress'])
                  for item in listing.data['items']}
        self.assertEqual(states, {'Kestrel': ('working', 1), 'Merlin': ('idle', 0), 'Osprey': ('idle', 0)})
        # The single-agent read and the list agree.
        self.assertEqual(self.next()['attention']['counts'],
                         next(item for item in listing.data['items'] if item['name'] == 'Kestrel')['attention']['counts'])

    def _keep_alive_agent_list(self):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        self.addCleanup(client.close)
        client.connect()
        connection = client.sock

        def read_agent():
            client.request('GET', '/v1/agents?limit=20',
                           headers={'Authorization': 'Bearer ' + self.people['alex']})
            response = client.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, 200, data)
            self.assertIs(client.sock, connection)
            return next(item for item in data['items'] if item['id'] == self.agent_id)

        return read_agent

    def test_keep_alive_list_sees_claim_committed_between_requests(self):
        read_agent = self._keep_alive_agent_list()
        self.assertEqual(read_agent()['attention']['counts']['claimed'], 0)

        # The write runs on a different connection while the original socket stays open.
        self.claim(self.tasks[0])
        self.assertEqual(read_agent()['attention']['counts']['claimed'], 1)

    def test_keep_alive_list_respects_removed_grant_and_reads_fresh_on_restore(self):
        self.claim(self.tasks[0])
        read_agent = self._keep_alive_agent_list()
        self.assertEqual(read_agent()['attention']['counts']['claimed'], 1)

        route = '/v1/agents/' + self.agent_id
        for projects in ([], [self.project]):
            changed = self.request('PATCH', route, {'projects': projects}, token=self.people['alex'])
            self.assertEqual(changed.status, 200, changed.data)
            if not projects:
                agent = read_agent()
                self.assertEqual(agent['projects'], [])
                self.assertEqual(agent['attention']['counts']['claimed'], 0)
                self.assertNotIn(self.tasks[0], agent['resume_prompt'])

        self.claim(self.tasks[1])
        self.assertEqual(read_agent()['attention']['counts']['claimed'], 2)

    def test_agents_page_bounds_roster_scans_and_project_reads(self):
        second = self.create_project(self.people['alex'], 'Beta')
        projects = [self.project, second]
        owner = self.service.authenticate(self.people['alex']).user_id
        promoted = self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, owner),
                                {'role': 'coordinator'}, token=self.admin)
        self.assertEqual(promoted.status, 200, promoted.data)
        # Exactly one reviewer/project pair exercises both standing checks. Workers
        # still cover reads of the second project.
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id,
                               {'role': 'reviewer'}, token=self.people['alex'])
        self.assertEqual(changed.status, 200, changed.data)
        granted = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.project, self.agent_id),
                               {}, token=self.people['blair'])
        self.assertEqual(granted.status, 200, granted.data)
        self.assertTrue(self.service.agent_approves(self.agent_id, self.project))
        worker_tokens = []
        osprey = None
        osprey_token = None
        for name in ('Merlin', 'Osprey'):
            made = self.request('POST', '/v1/agents',
                                {'name': name, 'working_directory': '/home/alex/' + name,
                                 'projects': projects, 'role': 'worker'}, token=self.people['alex'])
            self.assertEqual(made.status, 201, made.data)
            worker_tokens.append(made.data['credential']['secret'])
            if name == 'Osprey':
                osprey = made.data['agent']['id']
                osprey_token = made.data['credential']['secret']

        credentials = CredentialStore(self.service.state['credentials'])
        # Count credential lookups independently of the session's whole-state save.
        with patch.dict(self.service.state, {'credentials': credentials}), \
                patch.object(self.store, 'save_soon', return_value=True), \
                patch.object(self.service, '_visible_project_ids',
                             wraps=self.service._visible_project_ids) as visible, \
                patch.object(self.backend, 'claiming_state',
                             wraps=self.backend.claiming_state) as claiming, \
                patch.object(http_service.ApiHandler, '_agent_may_read', autospec=True,
                             side_effect=http_service.ApiHandler._agent_may_read) as authority:
            reply = self.request('GET', '/v1/agents?limit=20', token=self.people['alex'])

        self.assertEqual((reply.status, reply.data['total']), (200, 3), reply.data)
        self.assertEqual(credentials.scans, 1, 'credential store scans with a reviewer that may approve')
        for agent in reply.data['items']:
            self.assertEqual(agent['owner_grantable_projects'], sorted(projects))
            self.assertEqual(len(agent['credentials']), 1)
            self.assertEqual(agent['scopes_differ'], [])
            self.assertGreater(agent['attention']['counts']['claimable'], 0)
            self.assertEqual(agent['attention']['counts']['read_errors'], 0)
        for phase, calls, budget in (
            ('caller project visibility', visible.call_count, 1),
            ('claiming file reads', claiming.call_count, len(projects)),
            # One check admits each project's read; one rechecks the result
            # before the response. Neither is repeated for each agent.
            ('project authority checks on successful reads', authority.call_count, 2 * len(projects)),
        ):
            with self.subTest(phase=phase):
                self.assertLessEqual(calls, budget)

        # An actual review action for another agent of the same owner also runs
        # the by-agent approval checks that produce the hint.
        task = self.tasks[0]
        self.assertEqual(200, self.request('POST', self.base(task) + '/claim', {}, token=worker_tokens[0]).status)
        self.review(worker_tokens[0], task, 'contribute', previous=None, **fixes.CONTRIBUTION)
        credentials = CredentialStore(self.service.state['credentials'])
        with patch.dict(self.service.state, {'credentials': credentials}), \
                patch.object(self.store, 'save_soon', return_value=True):
            reply = self.request('GET', '/v1/agents?limit=20', token=self.people['alex'])
        self.assertEqual(200, reply.status, reply.data)
        reviewer = next(item for item in reply.data['items'] if item['id'] == self.agent_id)
        self.assertEqual(1, reviewer['attention']['counts']['to_review'])
        self.assertEqual(credentials.scans, 1, 'credential store scans with an approval hint')

        # Revoking a worker's last credential must keep roster credential scans bounded to 1
        # (no extra per-dead-worker credential table scan in wake status derivation).
        wake_post = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge',
            'bridge_version': '0.14.17',
            'watching': True,
            'on_work': 'submit',
            'max_wakes_per_hour': 12,
            'poll_seconds': 20,
            'status': 'awake',
            'reason': None,
            'last_wake_at': None,
            'last_wake_fp': None,
            'last_tool_at': None,
        }, token=osprey_token)
        self.assertEqual(wake_post.status, 200, wake_post.data)
        osprey_card = next(item for item in reply.data['items'] if item['id'] == osprey)
        for cred in osprey_card['credentials']:
            rev = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (osprey, cred['id']),
                               {}, token=self.people['alex'])
            self.assertIn(rev.status, (200, 204), rev.data)
        credentials_after = CredentialStore(self.service.state['credentials'])
        with patch.dict(self.service.state, {'credentials': credentials_after}), \
                patch.object(self.store, 'save_soon', return_value=True):
            reply_after = self.request('GET', '/v1/agents?limit=20', token=self.people['alex'])
        self.assertEqual((reply_after.status, reply_after.data['total']), (200, 3), reply_after.data)
        dead_card = next(item for item in reply_after.data['items'] if item['id'] == osprey)
        self.assertTrue(all(not c['working'] for c in dead_card['credentials']))
        self.assertEqual(dead_card['wake']['wake_state'], 'not-awake')
        self.assertEqual(dead_card['wake']['wake_reason'], 'no-working-credential')
        self.assertLessEqual(credentials_after.scans, 1)

    def test_agents_page_bounds_worker_attribution_scans(self):
        alex, blair = self.people['alex'], self.people['blair']
        owner = self.service.authenticate(alex).user_id
        promoted = self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, owner),
                                {'role': 'owner'}, token=self.admin)
        self.assertEqual(promoted.status, 200, promoted.data)
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'role': 'reviewer'}, token=alex)
        self.assertEqual(changed.status, 200, changed.data)
        reviewers = [self.agent_id]
        for name in ('Merlin', 'Osprey'):
            made = self.request('POST', '/v1/agents',
                                {'name': name, 'working_directory': '/home/alex/' + name,
                                 'projects': [self.project], 'role': 'reviewer'}, token=alex)
            self.assertEqual(made.status, 201, made.data)
            reviewers.append(made.data['agent']['id'])
        for agent in reviewers:
            grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.project, agent),
                                 {}, token=blair)
            self.assertEqual(grant.status, 200, grant.data)
            self.assertTrue(self.service.agent_approves(agent, self.project))

        def issue(token, name):
            return self.issue_credential(token, self.project, label=name, actor=name,
                                         scopes=['tasks', 'reviews', 'feedback'])

        def revoke(token, credential):
            answer = self.request('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
                                  % (self.project, credential['id']), {}, token=token)
            self.assertEqual(answer.status, 204, answer.data)

        own = issue(alex, 'own-lane')
        other = issue(blair, 'other-lane')
        revoke(blair, issue(blair, 'shared-lane'))
        shared = issue(alex, 'shared-lane')
        deliveries = []
        for task, credential, name in zip(self.tasks, (own, other, shared), ('own-lane', 'other-lane', 'shared-lane')):
            actor = name + '/shift'
            answer = self.request('POST', self.base(task) + '/claim', {'actor': actor}, token=credential['secret'])
            self.assertEqual(answer.status, 200, answer.data)
            deliveries.append(self.review(credential['secret'], task, 'contribute', previous=None,
                                          actor=actor, **fixes.CONTRIBUTION))
        self.review(other['secret'], self.tasks[0], 'recommend', contribution=deliveries[0],
                    commit=fixes.COMMIT, verdict='approve', summary='Reviewed', items=[])
        revoke(alex, own)
        self.service.approval_by_another_party = True
        blair_principal = self.service.authenticate(blair)
        nested = self.service.issue_credential(blair_principal, self.project, actor='own-lane/elsewhere',
                                               actor_checked=True)

        unpaged = self.request('GET', '/v1/agents', token=alex)
        self.assertEqual(unpaged.status, 200, unpaged.data)
        credentials = CredentialStore(self.service.state['credentials'])
        actions = {}
        make_actions = http_service.ApiHandler._agent_review_actions

        def capture(handler, principal, agent, *args, **kwargs):
            rows = make_actions(handler, principal, agent, *args, **kwargs)
            actions[agent['id']] = {row['task']: row for row in rows}
            return rows

        with patch.dict(self.service.state, {'credentials': credentials}), \
                patch.object(self.store, 'save_soon', return_value=True), \
                patch.object(http_service.ApiHandler, '_agent_review_actions', autospec=True, side_effect=capture):
            page = self.request('GET', '/v1/agents?limit=3', token=alex)
        self.assertEqual(page.status, 200, page.data)
        self.assertEqual(3, page.data['total'])
        for response in (unpaged, page):
            for item in response.data['items']:
                del item['attention']['computed_at']
        self.assertEqual(unpaged.data['items'], page.data['items'])
        for card in page.data['items']:
            with self.subTest(agent=card['id']):
                self.assertEqual(2, card['attention']['counts']['to_review'])
                rows = actions[card['id']]
                self.assertEqual(set(self.tasks[:2]), set(rows))
                self.assertIn('case: worker-credential', rows[self.tasks[0]]['reason'])
                self.assertEqual(['other-lane'], rows[self.tasks[0]]['recommended_by'])

        # A newly shared namespace must also narrow an in-flight page's hints.
        read = self.backend.review_queue

        def issue_during_read(*args, **kwargs):
            self.service.revoke_credential(blair_principal, self.project, nested['id'])
            self.service.issue_credential(blair_principal, self.project, actor='OWN-LANE', actor_checked=True)
            return read(*args, **kwargs)

        with patch.object(self.backend, 'review_queue', side_effect=issue_during_read) as queue:
            narrowed = self.request('GET', '/v1/agents?limit=3', token=alex)
        self.assertEqual(narrowed.status, 200, narrowed.data)
        queue.assert_called_once()
        self.assertEqual([1, 1, 1], [card['attention']['counts']['to_review'] for card in narrowed.data['items']])
        self.assertEqual(credentials.scans, 1, 'credential scans with worker-named rows and approving reviewers')

    def test_agents_page_refreshes_worker_index_in_place_after_an_empty_roster(self):
        alex, blair = self.people['alex'], self.people['blair']
        owner = self.service.authenticate(alex).user_id
        promoted = self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, owner),
                                {'role': 'owner'}, token=self.admin)
        self.assertEqual(200, promoted.status, promoted.data)
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'role': 'reviewer'}, token=alex)
        self.assertEqual(200, changed.status, changed.data)
        made = self.request('POST', '/v1/agents',
                            {'name': 'Osprey', 'working_directory': '/home/alex/osprey',
                             'projects': [self.project], 'role': 'reviewer'}, token=alex)
        self.assertEqual(201, made.status, made.data)
        for agent_id in (self.agent_id, made.data['agent']['id']):
            grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.project, agent_id),
                                 {}, token=blair)
            self.assertEqual(200, grant.status, grant.data)
            self.assertTrue(self.service.agent_approves(agent_id, self.project))

        # Seed both historical issuers before the first page. Issuing after the empty
        # page would populate its index directly and hide a missing roster refresh.
        old = self.issue_credential(blair, self.project, label='Shared', actor='shared-lane')
        revoked = self.request('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
                               % (self.project, old['id']), {}, token=blair)
        self.assertEqual(204, revoked.status, revoked.data)
        shared = self.issue_credential(alex, self.project, label='Shared', actor='shared-lane')
        separate = self.issue_credential(blair, self.project, label='Separate', actor='separate-lane')
        for task, credential in zip(self.tasks, (shared, separate)):
            actor = credential['actor'] + '/shift'
            token = credential['secret']
            claimed = self.request('POST', self.base(task) + '/claim', {'actor': actor}, token=token)
            self.assertEqual(200, claimed.status, claimed.data)
            self.review(token, task, 'contribute', previous=None, actor=actor, **fixes.CONTRIBUTION)
        self.service.approval_by_another_party = True

        empty = self.request('GET', '/v1/agents?limit=2', token=blair)
        self.assertEqual(200, empty.status, empty.data)
        self.assertEqual((0, []), (empty.data['total'], empty.data['items']))
        index = self.service._page_worker_credential_ids
        self.assertEqual({}, index)

        full = self.request('GET', '/v1/agents', token=alex)
        page = self.request('GET', '/v1/agents?limit=2', token=alex)
        for response in (full, page):
            self.assertEqual(200, response.status, response.data)
            self.assertEqual(2, response.data['total'])
            for card in response.data['items']:
                del card['attention']['computed_at']
        review_counts = [card['attention']['counts']['to_review'] for card in full.data['items']]
        self.assertEqual([1, 1], review_counts)
        self.assertEqual(review_counts, [card['attention']['counts']['to_review'] for card in page.data['items']])
        self.assertEqual(full.data['items'], page.data['items'])
        self.assertIs(index, self.service._page_worker_credential_ids)

    def test_page_passes_only_its_agent_ids_to_standing_checks(self):
        alex = self.people['alex']
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'role': 'reviewer'}, token=alex)
        self.assertEqual(changed.status, 200, changed.data)
        made = self.request('POST', '/v1/agents', {'name': 'Merlin', 'working_directory': '/home/alex/merlin',
                            'projects': [self.project], 'role': 'reviewer'}, token=alex)
        self.assertEqual(made.status, 201, made.data)
        service = self.service
        results = []
        select_page = service.agent_page

        def capture(*args, **kwargs):
            result = select_page(*args, **kwargs)
            results.append(result[3])
            return result

        with patch.object(service, 'agent_page', side_effect=capture), \
                patch.object(service, 'agent_review_standing', wraps=service.agent_review_standing) as standing, \
                patch.object(service, 'agent_approves', wraps=service.agent_approves) as approves:
            reply = self.request('GET', '/v1/agents?limit=1', token=alex)
        self.assertEqual(reply.status, 200, reply.data)
        self.assertEqual(2, reply.data['total'])
        card, = reply.data['items']
        credential, = card['credentials']
        self.assertEqual([{card['id']: (credential['id'],)}], results)
        for check in (standing, approves):
            check.assert_called_once()
            self.assertEqual((card['id'], self.project), check.call_args.args)
            self.assertEqual((credential['id'],), check.call_args.kwargs['credential_ids'])

    def test_indexed_approval_rejects_a_sibling_agents_key(self):
        alex = self.people['alex']
        owner = self.service.authenticate(alex).user_id
        promoted = self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, owner),
                                {'role': 'coordinator'}, token=self.admin)
        self.assertEqual(promoted.status, 200, promoted.data)
        made = self.request('POST', '/v1/agents', {'name': 'Merlin', 'working_directory': '/home/alex/merlin',
                            'projects': [self.project]}, token=alex)
        self.assertEqual(made.status, 201, made.data)
        sibling, foreign_key = made.data['agent']['id'], made.data['credential']['id']
        for agent in (self.agent_id, sibling):
            grant = self.request('PUT', '/v1/projects/%s/agents/%s/coordinator' % (self.project, agent),
                                 {}, token=self.people['blair'])
            self.assertEqual(grant.status, 200, grant.data)
        self.assertTrue(self.service.agent_approves(self.agent_id, self.project))
        self.assertTrue(self.service.agent_approves(sibling, self.project, credential_ids=(foreign_key,)))
        self.assertFalse(self.service.agent_approves(self.agent_id, self.project, credential_ids=(foreign_key,)))

    def test_indexed_reviewer_standing_checks_live_authority(self):
        service = self.service
        project, agent_id = self.project, self.agent_id
        agent = service.state['agents'][agent_id]
        owner = service.state['users'][agent['owner']]
        grant_issuer = service.authenticate(self.people['blair']).user_id
        members = service.state['memberships'][project]
        moment = service._expiry_now()
        with service.store.lock:
            ids = service._roster_credential_ids([agent])[agent_id]
            self.assertEqual(1, len(ids))
            key = service.state['credentials'][ids[0]]
            grant = {project: {agent_id: {'granted_by': grant_issuer}}}
            cases = (
                ('live owner', 'owner', {}, {}, {}, (True, True, True)),
                ('revoked key', 'owner', {'revoked': True}, {}, {}, (False, True, False)),
                ('expired key', 'owner', {'expires_at': moment}, {}, {}, (False, True, False)),
                ('raw-expired key', 'owner', {'agent_raw_expires_at': service._raw_now()}, {}, {},
                 (False, True, False)),
                ('key too old', 'owner', {'agent_written_raw': 0}, {}, {},
                 (False, True, False)),
                ('read-only scope', 'owner', {'scopes': ['read']}, {}, {}, (False, True, True)),
                ('carrier-only scope', 'owner', {'scopes': ['nudges']}, {}, {}, (False, True, False)),
                ('disabled owner', 'owner', {}, {'disabled': True}, {}, (False, False, False)),
                ('demoted owner', 'viewer', {}, {}, {}, (False, False, False)),
                ('superuser owner', 'viewer', {}, {'superuser': True}, {}, (True, True, True)),
                ('disabled agent', 'owner', {}, {}, {'enabled': False}, (False, False, False)),
                ('removed project', 'owner', {}, {}, {'projects': []}, (False, False, False)),
                ('key from another owner', 'owner', {'user_id': grant_issuer}, {}, {}, (False, True, False)),
            )
            with patch.dict(service.state, {'coordinator_grants': grant}):
                for label, role, change_key, change_owner, change_agent, expected in cases:
                    with self.subTest(case=label), patch.dict(members, {owner['id']: role}), \
                            patch.dict(key, change_key), patch.dict(owner, change_owner), patch.dict(agent, change_agent):
                        full = (*service.agent_review_standing(agent_id, project, moment=moment),
                                service.agent_approves(agent_id, project, moment=moment))
                        indexed = (*service.agent_review_standing(agent_id, project, moment=moment, credential_ids=ids),
                                   service.agent_approves(agent_id, project, moment=moment, credential_ids=ids))
                        self.assertEqual(expected, indexed)
                        self.assertEqual(full, indexed)
                with patch.dict(members, {owner['id']: 'owner'}), patch.dict(service.state['credentials']):
                    del service.state['credentials'][ids[0]]
                    self.assertEqual((False, True),
                                     service.agent_review_standing(agent_id, project, moment=moment, credential_ids=ids))
                    self.assertFalse(service.agent_approves(agent_id, project, moment=moment, credential_ids=ids))

    def test_paged_roster_resolves_grouped_credential_ids_again_after_revoke(self):
        owner = self.service.authenticate(self.people['alex'])
        route = '/v1/agents/' + self.agent_id
        issued = self.request('POST', route + '/credentials', {'scopes': ['read']},
                              token=self.people['alex'])
        self.assertEqual(201, issued.status, issued.data)
        credential = issued.data['credential']['id']
        path = '/v1/agents?limit=1'
        before = self.request('GET', path, token=self.people['alex'])
        self.assertEqual(200, before.status, before.data)
        self.assertEqual(2, len(before.data['items'][0]['scopes_differ']))
        grouped = getattr(self.service, '_roster_credential_ids', None)

        def revoke_after_grouping(agents, **kwargs):
            by_agent = grouped(agents, **kwargs)
            self.assertIn(credential, by_agent[self.agent_id])
            self.service.revoke_agent_credential(owner, self.agent_id, credential)
            return by_agent

        with patch.object(self.service, '_roster_credential_ids', create=True,
                          side_effect=revoke_after_grouping) as grouping:
            answer = self.request('GET', path, token=self.people['alex'])
        self.assertEqual(200, answer.status, answer.data)
        grouping.assert_called_once()
        card = answer.data['items'][0]
        credentials = {row['id']: row['working'] for row in card['credentials']}
        self.assertIs(credentials[credential], False)
        self.assertEqual(1, sum(credentials.values()))
        self.assertEqual([], card['scopes_differ'])

    def test_paged_roster_key_rotation_stays_awake_consistently(self):
        """r10/r11 PM-2 / R1: key rotation (1 -> 2 -> 1) right after _roster_credential_ids stays awake consistently."""
        owner = self.service.authenticate(self.people['alex'])
        wake_post = self.request('POST', '/v1/agents/me/wake-status', {
            'client_kind': 'vscode-bridge', 'bridge_version': '0.14.17',
            'watching': True, 'on_work': 'submit', 'max_wakes_per_hour': 12,
            'poll_seconds': 20, 'status': 'awake',
        }, token=self.secret)
        self.assertEqual(200, wake_post.status, wake_post.data)
        before = self.request('GET', '/v1/agents?limit=1', token=self.people['alex'])
        self.assertEqual(200, before.status, before.data)
        old_cid = before.data['items'][0]['credentials'][0]['id']
        grouped = self.service._roster_credential_ids
        rotated = [False]

        def rotate_after_grouping(agents, **kwargs):
            by_agent = grouped(agents, **kwargs)
            if not rotated[0]:
                rotated[0] = True
                self.service.issue_agent_credential(owner, self.agent_id,
                                                    scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
                self.service.revoke_agent_credential(owner, self.agent_id, old_cid)
            return by_agent

        with patch.object(self.service, '_roster_credential_ids', side_effect=rotate_after_grouping):
            answer = self.request('GET', '/v1/agents?limit=1', token=self.people['alex'])
        self.assertEqual(200, answer.status, answer.data)
        self.assertTrue(rotated[0])
        card = answer.data['items'][0]
        self.assertTrue(any(c['working'] for c in card['credentials']), card['credentials'])
        self.assertEqual('awake', card['wake']['wake_state'], card['wake'])
        self.assertIsNone(card['wake']['wake_reason'])

    def test_paged_success_discards_work_if_membership_ends_during_read(self):
        self.claim(self.tasks[0])
        user = self.service.authenticate(self.people['alex']).user_id
        read = self.backend.agent_tasks

        def drop_membership_after_read(*args, **kwargs):
            result = read(*args, **kwargs)
            with self.service.store.lock:
                self.service.state['memberships'][self.project].pop(user)
            return result

        with patch.object(self.backend, 'agent_tasks', side_effect=drop_membership_after_read) as own:
            answer = self.request('GET', '/v1/agents?limit=1', token=self.people['alex'])
        self.assertEqual(200, answer.status, answer.data)
        own.assert_called_once()
        card = answer.data['items'][0]
        self.assertEqual(0, card['attention']['counts']['claimed'])
        self.assertEqual(0, card['attention']['counts']['read_errors'])
        self.assertNotIn(self.tasks[0], json.dumps(card))
        self.assertEqual('claiming;dur=0.000, work;dur=0.000, own;dur=0.000, agents;desc="1", projects;desc="0"',
                         answer.headers.get('server-timing'))

    def test_agents_timing_is_only_on_authorized_successful_paged_reads(self):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        self.addCleanup(client.close)
        client.connect()
        connection = client.sock

        def request(path, token):
            client.request('GET', path, headers=({'Authorization': 'Bearer ' + token} if token else {}))
            response = client.getresponse()
            response.read()
            self.assertIs(connection, client.sock)
            return response.status, response.getheader('Server-Timing')

        status, timing = request('/v1/agents?limit=1', self.people['alex'])
        self.assertEqual(200, status)
        self.assertRegex(timing or '', r'^claiming;dur=\d+\.\d{3}, work;dur=\d+\.\d{3}, '
                         r'own;dur=\d+\.\d{3}, agents;desc="1", projects;desc="1"$')
        self.assertNotIn(self.project, timing)
        for path, token, expected in (
            ('/v1/agents', self.people['alex'], 200),
            ('/v1/agents?unconfirmed=invalid', self.people['alex'], 422),
            ('/v1/agents?limit=1', None, 401),
            ('/v1/agents?limit=1', self.secret, 403),
        ):
            with self.subTest(path=path, expected=expected):
                self.assertEqual((expected, None), request(path, token))

    def test_paged_multiple_owner_decision_uses_the_whole_visible_roster(self):
        made = self.request('POST', '/v1/agents',
                            {'name': 'Another owner agent', 'working_directory': '/home/blair/agent'},
                            token=self.people['blair'])
        self.assertEqual(201, made.status, made.data)
        for token, count, multiple in ((self.admin, 2, True), (self.people['alex'], 1, False)):
            with self.subTest(multiple=multiple):
                answer = self.request('GET', '/v1/agents?limit=1', token=token)
                self.assertEqual(200, answer.status, answer.data)
                self.assertEqual(1, len(answer.data['items']))
                self.assertEqual(count, answer.data['total'])
                self.assertIs(answer.data.get('multiple_owners'), multiple)

    def test_a_superuser_demoted_during_the_native_reads_gets_403_and_no_other_owners_agent(self):
        # kittrial-5bb.596 r2 (pin-superuser-demotion, rc-596r1): the race the r1 re-check closes. The admin, a
        # superuser, lists agents; alex's agent is in a project, so the page reads it natively. While that read runs,
        # the admin's superuser flag is removed. The answer is 403, with nothing of alex's agent (its folder path
        # included). On main the in-flight request answered 200 with it; Opus's m7 deletes the re-check.
        admin = self.service.authenticate(self.admin).user_id
        read = http_service.ApiHandler._agent_project_tasks
        demoted = []

        def demote_during_read(handler, *args, **kwargs):
            result = read(handler, *args, **kwargs)
            if not demoted:
                with self.service.store.lock:
                    self.service.state['users'][admin]['superuser'] = False
                demoted.append(True)
            return result

        with patch.object(http_service.ApiHandler, '_agent_project_tasks', autospec=True,
                          side_effect=demote_during_read):
            answer = self.request('GET', '/v1/agents?limit=20', token=self.admin)
        self.assertEqual([True], demoted)
        self.assertEqual(403, answer.status, answer.data)
        body = json.dumps(answer.data)
        self.assertNotIn(self.agent_id, body)
        self.assertNotIn('/home/alex/kestrel', body)

    def test_a_project_the_caller_may_not_read_never_reaches_the_native_reader(self):
        # kittrial-5bb.596 r2 (pin-denied-project-skip, rc-596r1): alex's agent is granted a second project, then alex
        # leaves it. The page reads only the project alex may read (one claiming read for it); the denied project
        # reaches none of the three readers (Opus's m2 reads it and throws the result away).
        beta = self.create_project(self.admin, 'Beta')
        user = self.service.authenticate(self.people['alex']).user_id
        added = self.request('PUT', '/v1/projects/%s/members/%s' % (beta, user), {'role': 'contributor'},
                             token=self.admin)
        self.assertIn(added.status, (200, 201), added.data)
        changed = self.request('PATCH', '/v1/agents/' + self.agent_id, {'projects': [self.project, beta]},
                               token=self.people['alex'])
        self.assertEqual(200, changed.status, changed.data)
        with self.service.store.lock:
            self.service.state['memberships'][beta].pop(user)
            self.service.store.save()
        seen = {'claiming': [], 'work': [], 'own': []}

        def spy(name, original):
            def wrapper(handler, project_id, *args, **kwargs):
                seen[name].append(project_id)
                return original(handler, project_id, *args, **kwargs)
            return wrapper
        from contextlib import ExitStack
        with ExitStack() as stack:
            # The three native readers of the page; a reader this tree does not have is not spied on (main has no
            # _agent_own_snapshot), so the same test measures main's behaviour too.
            for name, attribute in (('claiming', '_claiming_mode'), ('work', '_agent_project_tasks'),
                                    ('own', '_agent_own_snapshot')):
                original = getattr(http_service.ApiHandler, attribute, None)
                if original is None:
                    seen.pop(name)
                    continue
                stack.enter_context(patch.object(http_service.ApiHandler, attribute, autospec=True,
                                                 side_effect=spy(name, original)))
            answer = self.request('GET', '/v1/agents?limit=20', token=self.people['alex'])
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual([self.project], seen['claiming'])                 # one claiming read, for alpha only
        for name, projects in seen.items():
            with self.subTest(reader=name):
                self.assertTrue(projects)
                self.assertNotIn(beta, projects)
                self.assertEqual({self.project}, set(projects))
        self.assertIn('projects;desc="1"', answer.headers.get('server-timing') or '')

    def test_a_task_the_agent_was_only_named_to_review_is_not_its_own(self):
        # `work --owner X` also lists tasks X was named to review; those rows belong to
        # somebody else and must not count as the agent's claimed work.
        read = self.backend.agent_tasks(self.project, 'somebody-else')
        self.assertEqual(read, {'tasks': [], 'complete': True})
        self.assertEqual(self.backend.agent_tasks(self.project, '--help'), {'tasks': [], 'complete': True})
        # The canonical view as it answers when `me` holds one task and was named to
        # review another (writing a review request needs the write switch, so the page
        # is given directly). One `work --whole` read (kittrial-5bb.592 r4; two pages before).
        pages = [{'items': [{'task': 'mine', 'title': 'm', 'owner': 'me', 'status': 'in_progress',
                             'review_state': 'none', 'contribution_id': None, 'pending_change_requests': [],
                             'open_items': 2, 'checkpoint_at': '2026-10-04T10:00:00Z', 'newer_activity': True},
                            {'task': 'named', 'title': 'n', 'owner': 'someone', 'status': 'in_progress',
                             'review_state': 'awaiting-review', 'contribution_id': 'c-1', 'review_request': True},
                            {'task': 'unowned', 'title': 'u', 'owner': None, 'status': 'open',
                             'review_state': 'none'}, 'not a row'], 'next_offset': None}]
        asked = []

        def run(action, project_id, actor, args, *rest, **kwargs):
            asked.append(list(args))
            return pages[len(asked) - 1]
        self.backend._run = run
        read = self.backend.agent_tasks(self.project, 'me')
        self.assertEqual(([task['id'] for task in read['tasks']], read['complete']), (['mine'], True))
        self.assertEqual(read['tasks'][0], {
            'id': 'mine', 'title': 'm', 'status': 'in_progress', 'assignee': 'me', 'review_state': 'none',
            'assignee_comment_pending': False,
            'contribution_id': None, 'pending_change_requests': [], 'open_items': 2, 'blocking_items':2,
            # The canonical page says no item count here, so the move sentence falls back
            # to the request ids it can see (kittrial-5bb.249).
            'pending_review_items': None,
            # An older/omitted field reads unknown, which `review_move` treats as not
            # redelivered (kittrial-5bb.253 item 1).
            'redelivered': None,
            # The same older page carries no open review items: unknown (kittrial-5bb.431).
            'open_review_items': None, 'open_review_items_total': None,
            'checkpoint_at': '2026-10-04T10:00:00Z', 'newer_activity': True,
            # This page is an older endpoint's canonical row: it omits the stable
            # marker and its counts, which honestly read unknown (kittrial-5bb.351).
            'newer_activity_marker': None, 'newer_activity_fields': None,
            # The checkpoint-independent wait marker (kittrial-5bb.369) is omitted by
            # the same older page and honestly reads unknown.
            'wait_newer_activity_marker': None,
            # The holder's declared wake time (kittrial-5bb.509) is carried by the same
            # row family; this older page omits it, so it honestly reads None.
            'lane_not_before': None,
            # The one wake sentence (kittrial-5bb.588 T4): this older page omits it, so None.
            'wake_summary': None,
            'newer_activity_by_others': None,
            'newer_activity_own': None, 'newer_activity_coverage': None,
            'unresolved_directions': None})
        self.assertEqual(asked, [['--owner', 'me', '--whole', '--offset', '0', '--json']])
        # Unfiltered (the owners' list): every HELD task, never an unassigned one, from the
        # review queue read (the same view), given or read here.
        asked.clear()
        read = self.backend.agent_tasks(self.project)
        self.assertEqual(sorted(task['id'] for task in read['tasks']), ['mine', 'named'])
        self.assertTrue(all('--owner' not in args for args in asked))
        mine = next(task for task in read['tasks'] if task['id'] == 'mine')
        self.assertEqual((mine['open_items'], mine['checkpoint_at'], mine['newer_activity'], mine['assignee']),
                         (2, '2026-10-04T10:00:00Z', True, 'me'))
        given = {'items': [{'id': 'x', 'title': 't', 'status': 'open', 'assignee': 'me', 'review_state': 'none',
                            'contribution': None, 'attention': None},
                           {'id': 'y', 'assignee': None}], 'complete': False}
        asked.clear()
        read = self.backend.agent_tasks(self.project, None, queue=given)
        self.assertEqual(([task['id'] for task in read['tasks']], read['complete'], asked), (['x'], False, []))
        self.assertEqual((read['tasks'][0]['open_items'], read['tasks'][0]['pending_change_requests']), (0, []))
        # The bound is reported, not read past: one read, and more remaining is incomplete (kittrial-5bb.592 r4).
        asked.clear()
        self.backend._run = lambda *a, **k: (asked.append(1), {'items': [], 'next_offset': 1000})[1]
        read = self.backend.agent_tasks(self.project, 'me')
        self.assertEqual((read['complete'], len(asked)), (False, 1))


class InProcessAttentionTests(test_http_agents.AgentHarness):
    """The same rules on the in-process backend."""

    def setUp(self):
        super().setUp()
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.alex = self.login('alex', 'alex-password-1')[0]
        self.project = self.create_project(self.alex, 'Alpha')
        self.agent_id, self.secret, _ = self.agent_secret(self.alex, projects=[self.project],
                                                          claim_limit=claim_limit.LIMIT_MAX)

    def task(self, title):
        created = self.request('POST', '/v1/projects/%s/tasks' % self.project, {'title': title}, token=self.alex)
        self.assertEqual(201, created.status, created.data)
        return created.data['id']

    def next(self):
        return self.request('GET', '/v1/agents/me/next', token=self.secret).data

    def test_in_progress_blocked_and_the_order(self):
        first, second, spare = self.task('first'), self.task('second'), self.task('spare')
        for task in (first, second):
            self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (self.project, task),
                                               token=self.secret).status)
        data = self.next()
        self.assertEqual(kinds(data), [('in-progress', task) for task in sorted((first, second))]
                         + [('claimable-task', spare)])
        self.assertEqual(data['attention']['state'], 'working')
        # A blocker recorded in the latest checkpoint.
        self.backend.state.setdefault('checkpoints', {})[second] = [
            {'created_at': '2026-10-04T10:00:00Z', 'open_items': [{'id': 'key', 'kind':'blocker', 'text': 'no key'}]}]
        data = self.next()
        self.assertEqual(kinds(data), [('blocked', second), ('in-progress', first), ('claimable-task', spare)])
        blocked = data['next_actions'][0]
        self.assertEqual((blocked['blocked_since'], blocked['open_items'], blocked['newer_activity']),
                         ('2026-10-04T10:00:00Z', 1, False))
        self.assertEqual(data['attention']['counts']['blocked'], 1)
        # A contribution waiting for review goes last.
        contributed = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (self.project, first),
                                   {'operation': 'contribute', 'commit': test_http_agents.COMMIT,
                                    'base_commit': test_http_agents.BASE, 'bundle_sha256': test_http_agents.BUNDLE,
                                    'summary': 'delivered'}, token=self.secret)
        self.assertEqual(201, contributed.status, contributed.data)
        data = self.next()
        self.assertEqual(kinds(data), [('blocked', second), ('claimable-task', spare), ('awaiting-review', first)])
        self.assertEqual(data['attention']['state'], 'blocked')

    def test_both_backends_return_the_same_fields_for_an_own_task(self):
        task = self.task('first')
        self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (self.project, task), token=self.secret)
        actor = self.next()['agent']['actor']
        row = self.backend.agent_tasks(self.project, actor)['tasks'][0]
        # `pending_review_items` is additive (kittrial-5bb.249): the canonical open-item
        # count the move sentence needs, carried by both backends alike. `redelivered` is
        # additive too (kittrial-5bb.253 item 1).
        self.assertEqual(sorted(row), ['assignee', 'assignee_comment_pending', 'blocking_items', 'checkpoint_at', 'contribution_id', 'id', 'newer_activity',
                                       'newer_activity_by_others', 'newer_activity_coverage',
                                       'newer_activity_fields', 'newer_activity_marker', 'newer_activity_own',
                                       'open_items', 'pending_change_requests', 'pending_review_items',
                                       'redelivered',
                                       'review_state', 'status', 'title', 'unresolved_directions',
                                       'wait_newer_activity_marker', 'wake_summary'])
        self.assertEqual(self.backend.agent_tasks(self.project)['tasks'], [row])   # unfiltered: every held task

    def test_actor_filter_excludes_somebody_elses_work(self):
        task=self.task('somebody else')
        self.backend.state['tasks'][task]['assignee']='someone-else'
        self.assertEqual(self.backend.agent_tasks(self.project,'me')['tasks'],[])
        self.assertEqual([x['id'] for x in self.backend.agent_tasks(self.project,'someone-else')['tasks']],[task])

    def test_closed_delivered_task_disappears_from_attention(self):
        task=self.task('delivered')
        self.request('POST','/v1/projects/%s/tasks/%s/claim'%(self.project,task),token=self.secret)
        self.request('POST','/v1/projects/%s/tasks/%s/reviews'%(self.project,task),
                     {'operation':'contribute','commit':test_http_agents.COMMIT,'base_commit':test_http_agents.BASE,
                      'bundle_sha256':test_http_agents.BUNDLE,'summary':'done'},token=self.secret)
        self.backend.state['tasks'][task]['status']='closed'
        self.assertNotIn(task,[x['task'] for x in self.next()['next_actions']])

    def test_closed_approved_task_leaves_every_in_process_invitation(self):
        task=self.task('approved');base='/v1/projects/%s/tasks/%s'%(self.project,task)
        self.request('POST',base+'/claim',token=self.secret)
        self.request('POST',base+'/reviews',{'operation':'contribute','commit':test_http_agents.COMMIT,
                     'base_commit':test_http_agents.BASE,'bundle_sha256':test_http_agents.BUNDLE,
                     'summary':'done'},token=self.secret)
        # In-process review state is authoritative on its rows; no native records here.
        self.backend.state['tasks'][task]['review_state']='approved'
        self.assertIn(('awaiting-integration',task),kinds(self.next()))
        self.backend.state['tasks'][task]['status']='closed'
        before=json.dumps(self.backend.state,sort_keys=True)
        for route in ('/queue',):
            answer=self.request('GET','/v1/projects/'+self.project+route,token=self.secret)
            self.assertEqual(answer.status,200,answer.data)
            self.assertNotIn(task,[x['id'] for x in answer.data['items']])
        mine=self.request('GET','/v1/me/work',token=self.alex)
        self.assertEqual(mine.status,200,mine.data)
        self.assertNotIn(task,[x['id'] for x in mine.data['assigned']+mine.data['to_review']])
        data=self.next();self.assertNotIn(task,[x['task'] for x in data['next_actions']])
        self.assertEqual(data['attention']['counts']['awaiting_integration'],0)
        self.assertIsNone(http_service.next_action(self.backend.state['tasks'][task]))
        self.assertEqual(json.dumps(self.backend.state,sort_keys=True),before)

    def test_unreadable_checkpoint_does_not_become_zero_open_items(self):
        task=self.task('unknown checkpoint')
        self.request('POST','/v1/projects/%s/tasks/%s/claim'%(self.project,task),token=self.secret)
        self.backend.state.setdefault('checkpoints',{})[task]=['not a checkpoint']
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertEqual((action['kind'],action['open_items'],action['who']),('checkpoint-error',None,'operator'))

    def test_own_review_stays_quiet_then_owner_edit_wakes(self):
        task=self.task('blocker');base='/v1/projects/%s/tasks/%s'%(self.project,task)
        self.request('POST',base+'/claim',token=self.secret)
        cp=self.request('POST',base+'/checkpoints',
                        {'previous':None,'summary':'blocked','open_items':[{'id':'key','kind':'blocker','text':'Need a key.'}]},
                        token=self.secret)
        self.assertEqual(cp.status,201,cp.data)
        self.request('POST',base+'/reviews',
                     {'operation':'contribute','commit':test_http_agents.COMMIT,'base_commit':test_http_agents.BASE,
                      'bundle_sha256':test_http_agents.BUNDLE,'summary':'partial'},token=self.secret)
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertEqual(action['kind'],'awaiting-review')
        self.assertFalse(self.backend.agent_tasks(self.project)['tasks'][0]['newer_activity'])
        changed=self.request('PATCH',base,{'description':'The key is available.',
                             'version':self.backend.state['tasks'][task]['version']},token=self.alex)
        self.assertEqual(changed.status,200,changed.data)
        action=next(x for x in self.next()['next_actions'] if x['task']==task)
        self.assertTrue(self.backend.agent_tasks(self.project)['tasks'][0]['newer_activity'])

    def test_in_progress_edits_have_a_bounded_summary_without_acknowledgement(self):
        task = self.task('working'); base = '/v1/projects/%s/tasks/%s' % (self.project, task)
        self.request('POST', base + '/claim', token=self.secret)
        cp = self.request('POST', base + '/checkpoints', {'previous': None, 'summary': 'working', 'open_items': []}, token=self.secret)
        self.assertEqual(201, cp.status, cp.data)
        for i in range(8):
            version = self.backend.state['tasks'][task]['version']
            answer = self.request('PATCH', base, {'description': 'owner update %d <img>' % i, 'version': version}, token=self.alex)
            self.assertEqual(200, answer.status, answer.data)
        before = json.dumps(self.backend.state, sort_keys=True)
        for _ in range(2):
            action = next(x for x in self.next()['next_actions'] if x['task'] == task)
            self.assertEqual((action['kind'], action['newer_activity']), ('in-progress', True))
            summary = self.request('GET', action['links']['brief'], token=self.secret).data['newer']
            self.assertEqual((summary['other_count'], len(summary['entries']), summary['omitted']), (8, 5, 3))
            # The disposable in-process model keeps no per-entry checkpoint digests, so
            # its own summary stays 'unknown'; the canonical timestamp rule is pinned in
            # the endpoint cases above and in test_changes_since_checkpoint.
            self.assertEqual(summary['coverage'], 'unknown')
        self.assertEqual(before, json.dumps(self.backend.state, sort_keys=True))

    def test_every_other_open_review_state_names_who_acts_next(self):
        task=self.task('held');actor=self.next()['agent']['actor']
        self.request('POST','/v1/projects/%s/tasks/%s/claim'%(self.project,task),token=self.secret)
        row=dict(id=task,title='held',status='in_progress',assignee=actor,
                 contribution_id='delivery',open_items=0,pending_change_requests=[])
        texts = {'integrated': 'close the task or record what remains'}  # kittrial-5bb.336
        for state,who in [('legacy-review-ready','owner'),('integrated','owner'),
                          ('withdrawn','assignee'),('superseded','assignee'),
                          ('future-state','owner'),('error','operator')]:
            with self.subTest(state=state),patch.object(self.backend,'agent_tasks',
                    return_value={'tasks':[dict(row,review_state=state)],'complete':True}):
                action=next(x for x in self.next()['next_actions'] if x['task']==task)
                self.assertEqual((action['review_state'],action['who']),(state,who))
                self.assertIn(state,action['reason'])
                if state in texts:
                    self.assertIn(texts[state], action['reason'])

    def test_independent_counts_and_work_before_waiting(self):
        actor=self.next()['agent']['actor']
        rows=[dict(id='closed',title='closed',status='closed',assignee=actor,review_state='changes-requested',
                   contribution_id='a',open_items=1,pending_change_requests=['request-closed']),
              dict(id='blocked',title='blocked',status='open',assignee=actor,review_state='changes-requested',
                   contribution_id='b',open_items=1,pending_change_requests=['request-open']),
              dict(id='integrating',title='integrating',status='open',assignee=actor,
                   review_state='awaiting-integration',contribution_id='c',open_items=0),
              dict(id='review',title='review',status='open',assignee=actor,
                   review_state='awaiting-review',contribution_id='d',open_items=0),
              dict(id='working',title='working',status='in_progress',assignee=actor,
                   review_state='none',contribution_id=None,open_items=0)]
        with patch.object(self.backend,'agent_tasks',return_value={'tasks':rows,'complete':True}):
            d=self.next();counts=d['attention']['counts']
            self.assertEqual((counts['blocked'],counts['changes_requested'],counts['awaiting_review'],
                              counts['awaiting_integration'],counts['in_progress']),(0,2,1,1,1))
            self.assertEqual(d['attention']['state'],'changes-requested')
            # Once feedback and the blocker have gone, own implementation outranks waiting.
            rows[:]=rows[2:];d=self.next()
            self.assertEqual(d['attention']['state'],'working')
            self.assertEqual(kinds(d)[0],('in-progress','working'))


class RefusedClaimTests(test_http_agents.AgentHarness):
    """The refused-claim fall-through over HTTP (kittrial-5bb.6 review item 4).

    A refusal on a task that is not closed offers at most ten candidates and says the
    list was cut -- including a HELD task, whose status a real ``bd`` claim leaves
    ``in_progress`` (round-3 finding F1). A CLOSED task offers none and costs no
    fall-through read at all, even when it still has an assignee (F2).
    """

    def setUp(self):
        super().setUp()
        admin = self.admin_token()
        self.project = self.create_project(admin, 'Alpha')
        self.alex = self.create_account(admin, 'alex', 'alex-password-1')
        self.blair = self.create_account(admin, 'blair', 'blair-password-1')
        for user in (self.alex, self.blair):
            self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, user),
                         {'role': 'contributor'}, token=admin)
        self.alex_token = self.login('alex', 'alex-password-1')[0]
        self.blair_token = self.login('blair', 'blair-password-1')[0]
        self.A = self.agent_secret(self.alex_token, name='Kestrel', projects=[self.project],
                                   claim_limit=claim_limit.LIMIT_MAX)[1]
        self.B = self.agent_secret(self.blair_token, name='Merlin', projects=[self.project],
                                   claim_limit=claim_limit.LIMIT_MAX)[1]
        self.tasks = '/v1/projects/%s/tasks' % self.project
        self.reads = []
        original = self.backend.review_queue

        def counting(project_id, *args, **kwargs):
            self.reads.append(project_id)
            return original(project_id, *args, **kwargs)
        self.backend.review_queue = counting

    def task(self, title):
        made = self.request('POST', self.tasks, {'title': title}, token=self.alex_token)
        self.assertEqual(201, made.status, made.data)
        return made.data['id']

    def claim(self, secret, task):
        return self.request('POST', '%s/%s/claim' % (self.tasks, task), {}, token=secret)

    def detail(self, response):
        return (response.data.get('error') or {}).get('detail') or {}

    def test_an_open_refusal_is_bounded_and_a_closed_one_carries_none(self):
        held = self.task('held')
        self.assertEqual(200, self.claim(self.A, held).status)
        for index in range(http_service.CLAIM_CANDIDATES_LIMIT + 15):
            self.task('spare %03d' % index)
        self.reads.clear()
        refused = self.claim(self.B, held)
        self.assertEqual(409, refused.status)
        detail = self.detail(refused)
        self.assertEqual(len(detail['candidates']), http_service.CLAIM_CANDIDATES_LIMIT)
        self.assertTrue(detail['candidates_truncated'])
        self.assertNotIn(held, [row['task'] for row in detail['candidates']])
        self.assertEqual(len(self.reads), 1)
        # A HELD task is `in_progress` on a real tracker (bd's own claim sets it, F1): the
        # fall-through read is still made, so the refusal still carries the bounded
        # candidates. The in-process backend leaves a claimed task `open`; the endpoint
        # stub in test_claim_held.py holds both the status and the named holder.
        self.backend.state['tasks'][held]['status'] = 'in_progress'
        self.reads.clear()
        in_progress = self.claim(self.B, held)
        self.assertEqual(409, in_progress.status)
        detail = self.detail(in_progress)
        self.assertEqual(len(detail['candidates']), http_service.CLAIM_CANDIDATES_LIMIT)
        self.assertTrue(detail['candidates_truncated'])
        self.assertNotIn(held, [row['task'] for row in detail['candidates']])
        self.assertEqual(len(self.reads), 1)
        # A CLOSED task: no fall-through is possible, so no candidates and no read.
        closed = self.task('closed one')
        self.assertEqual(200, self.claim(self.A, closed).status)
        self.backend.state['tasks'][closed]['status'] = 'closed'
        self.reads.clear()
        not_open = self.claim(self.B, closed)
        self.assertEqual(409, not_open.status)
        self.assertIn('not open', (not_open.data['error'] or {}).get('message', ''))
        self.assertNotIn('candidates', self.detail(not_open))
        self.assertEqual(self.reads, [])


class ClaimCandidateTests(unittest.TestCase):
    """The refused-claim fall-through: bounded, filtered, never the refused task.

    kittrial-5bb.6 review item 4. The read itself is stubbed: this pins the selection
    rule, which the HTTP and CLI views all share.
    """

    def handler(self, items):
        handler = http_service.ApiHandler.__new__(http_service.ApiHandler)
        handler._review_queue = lambda project_id, shared=False: {'items': items}
        return handler

    def test_candidates_are_bounded_filtered_and_never_the_refused_task(self):
        # The rows the rule excludes come FIRST, so an implementation that offers every row
        # (the ``candidates-not-filtered`` mutant) puts one inside the returned ten.
        items = [dict(id='epic', title='an epic', claimable=False),
                 dict(id='taken', title='held by somebody', claimable=False),
                 dict(id='refused', title='the refused task', claimable=True)]
        items += [dict(id='c%02d' % i, title='claimable %d' % i, claimable=True) for i in range(25)]
        found, truncated = self.handler(items)._claim_candidates('proj', 'refused')
        self.assertEqual(len(found), http_service.CLAIM_CANDIDATES_LIMIT)
        self.assertEqual([row['task'] for row in found],
                         ['c%02d' % i for i in range(http_service.CLAIM_CANDIDATES_LIMIT)])
        # The list says it was cut instead of dropping rows silently.
        self.assertTrue(truncated)
        # Never the refused task, and never a row the shared rule does not call claimable.
        for excluded in ('refused', 'epic', 'taken'):
            self.assertNotIn(excluded, [row['task'] for row in found])
        # Not cut when the read holds no more than the cap.
        found, truncated = self.handler(items[:5])._claim_candidates('proj', 'other')
        self.assertEqual([row['task'] for row in found], ['refused', 'c00', 'c01'])
        self.assertFalse(truncated)
        # A read failure offers nothing and never changes the refusal.
        broken = http_service.ApiHandler.__new__(http_service.ApiHandler)

        def explode(project_id, shared=False):
            raise ValueError('no read')
        broken._review_queue = explode
        self.assertEqual(broken._claim_candidates('proj', 'x'), ([], False))

    def test_the_documented_candidate_cap_is_ten(self):
        self.assertEqual(http_service.CLAIM_CANDIDATES_LIMIT, 10)
        self.assertLess(http_service.CLAIM_CANDIDATES_LIMIT, http_service.AGENT_CLAIMABLE_LIMIT)


class ClassifyClaimableRuleTests(unittest.TestCase):
    """`agent_prompts.classify` uses the ONE claimable rule (kittrial-5bb.6 review item 4).

    Round 3's surviving mutant put classify back on the old open-and-unassigned test, which
    offers an epic, a gate, a job or a task LABELLED decision as claimable work. These rows
    carry no ``claimable`` field, so the fallback rule itself is exercised; the last check
    gives them the answer explicitly, which the old rule also ignored.
    """

    def rows(self):
        base = {'title': 'A task', 'status': 'open', 'assignee': None,
                'review_state': 'none', 'comments': [], 'labels': [], 'priority': 3}
        return [dict(base, id='plain', title='plain'),
                dict(base, id='epic', title='epic', issue_type='epic'),
                dict(base, id='gate', title='gate', issue_type='gate'),
                dict(base, id='job', title='job', issue_type='job'),
                dict(base, id='labelled', title='labelled', labels=['decision'])]

    def claimable(self, items):
        import agent_prompts
        from http_authority import CAP_READ, CAP_TASKS
        project = {'id': 'p1', 'name': 'Customer portal', 'role': 'contributor'}
        classes = agent_prompts.classify(project, {CAP_READ, CAP_TASKS}, items, 'usr_other',
                                         set(), agent_prompts.parse_time('2026-09-29T12:00:00Z'))
        return [item['id'] for item in classes['classes']['claimable']]

    def test_only_the_rows_the_one_rule_marks_claimable_are_offered(self):
        self.assertEqual(self.claimable(self.rows()), ['plain'])
        # A row that states its own answer is taken at its word, whatever its status says.
        declared = [dict(row, claimable=False) for row in self.rows()]
        self.assertEqual(self.claimable(declared), [])


if __name__ == '__main__':
    unittest.main()
