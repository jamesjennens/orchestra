"""Actual HTTP/EndpointBackend/pinned native assignment path on disposable state."""
import json
import os
import shlex
import stat
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
KIT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(KIT),str(KIT/'tests')]
import test_bd_label_aliases as fixture
from test_coordinator_rules_endpoint import RulesHelpers
import test_web_merge_slot as slot_fixture
import task_assignment

@unittest.skipIf(fixture.endpoint is None,'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(fixture.BD is None,'no real bd binary (set ORCHESTRA_BD_BIN)')
class NativeAssignmentTests(RulesHelpers,unittest.TestCase):
    web=slot_fixture.NativeWebSlotTests.web

    def test_successful_task_mutations_record_the_accepted_wakes_first_write(self):
        from wake_delivery import Queue

        harness, owner = self.web()
        actor = harness.admin_user['id']
        assignee, _ = self.member(harness, owner, 'first-wake-write')
        for action, old, body in (
            ('claim', None, {}),
            ('update', actor, {'title': 'Updated after the wake'}),
            ('release', actor, {'reason': 'Return the task'}),
            ('assign', actor, self.assignment_body(actor, assignee)),
        ):
            with self.subTest(action=action):
                task = self.task(title='Record wake activity from ' + action, assignee=old)
                if action == 'release':
                    started = self.r.bd('update', task, '--status', 'in_progress', '--json')
                    self.assertEqual(0, started.returncode, started.stderr)
                with harness.service.store.lock:
                    accepted_at = harness.service._now()
                    queue = Queue(harness.service.state, accepted_at)
                    move = {'project': 'pp', 'recipient': actor, 'task': task,
                            'source': task, 'reason': 'assignment', 'due_at': None}
                    [offer] = queue.observe('pp', {actor}, [move])
                    key = offer['id']
                    lease = queue.claim(key, 'fixture-carrier')
                    self.assertTrue(queue.begin(key, 'fixture-carrier', lease))
                    self.assertTrue(queue.result(key, 'fixture-carrier', lease, 'accepted'))
                path = '/v1/projects/pp/tasks/' + task
                if action == 'update':
                    reply = harness.request('PATCH', path, body, token=owner, key='wake-first-task-update')
                else:
                    reply = harness.request('POST', path + '/' + action, body, token=owner,
                                            key='wake-first-task-' + action)
                self.assertEqual(200, reply.status, reply.data)
                receipt = harness.service.state['wake_requests'][key]
                self.assertGreaterEqual(receipt.get('first_write_at', 0), accepted_at,
                                        type(reply.data).__name__ + ' response')

    def test_actual_assignment_notice_stale_cas_roles_and_replay_after_later_assignment(self):
        harness,owner=self.web()
        uid=harness.create_account(owner,'assignment-next','assignment-password-1')
        self.assertEqual(200,harness.request('PUT','/v1/projects/pp/members/'+uid,
                                           {'role':'contributor'},token=owner).status)
        contributor=harness.login('assignment-next','assignment-password-1')[0]
        old=harness.admin_user['id']
        tid=self.task(assignee=old)
        path='/v1/projects/pp/tasks/'+tid+'/assign'
        body=dict(expected_assignee=old,assignee=uid,reason='Next slice\nKeep review items',
                  allow_pending_review=False,allow_held_slot=False)
        before=self.rows()
        denied=harness.request('POST',path,body,token=contributor,key='denied-assignment-0001')
        self.assertEqual(403,denied.status,denied.data);self.assertEqual(before,self.rows())
        roster=harness.request('GET','/v1/projects/pp/assignment-roster?limit=1',token=owner)
        self.assertEqual(200,roster.status,roster.data)
        self.assertEqual(1,len(roster.data['items']));self.assertTrue(roster.data['next_cursor'])
        from urllib.parse import quote
        nextpage=harness.request('GET','/v1/projects/pp/assignment-roster?limit=1&cursor='+
                                 quote(roster.data['next_cursor'],safe=''),token=owner)
        self.assertEqual(200,nextpage.status,nextpage.data)
        self.assertNotEqual(roster.data['items'],nextpage.data['items'])
        for field in ('actor','assigned_by','project','task_id','capability','operation_id'):
            refused=harness.request('POST',path,dict(body,**{field:'forged'}),token=owner,key='forged-assignment-'+field)
            self.assertEqual(422,refused.status,refused.data)
        self.assertEqual(before,self.rows())
        harness.backend.faults['tasks.assign']=1
        lost=harness.request('POST',path,body,token=owner,key='actual-assignment-0001')
        self.assertEqual(503,lost.status,lost.data)
        first=harness.request('POST',path,body,token=owner,key='actual-assignment-0001')
        self.assertEqual(200,first.status,first.data)
        rows=self.rows();row=next(x for x in rows if x['id']==tid)
        self.assertEqual(uid,row['assignee'])
        prior=next(x for x in before if x['id']==tid)
        self.assertEqual(prior['status'],row['status'])
        notices=[c for c in row.get('comments',[]) if c['text'].startswith(task_assignment.PREFIX)]
        self.assertEqual(1,len(notices));notice=task_assignment.parse_comment(notices[0],project='pp',task=tid)
        self.assertIsNotNone(notice);self.assertEqual((old,uid,old),(notice['from'],notice['to'],notice['assigned_by']))
        # All three native readers consume the actual comment; the old holder's
        # work row stays visible only for the notice, with no ownership inference.
        import briefing,work,lanes
        for holder,message in ((old,'This task was taken from you by '),(uid,'Assigned to you by ')):
            brief=briefing.brief(rows,'pp',tid,journal=self.project,actor=holder)
            self.assertTrue(brief['assignment_notices']['items'][0]['message'].startswith(message))
            queue=work.queue(rows,holder,['--mine'],journal=self.project)
            item=next(x for x in queue['items'] if x['task']==tid)
            self.assertTrue(item['assignment_notices']['items'][0]['message'].startswith(message))
            self.assertEqual(uid,item['owner'])
            if holder==old:self.assertEqual('unknown',item['whose_move'])
            board=lanes.read(rows,holder,{'records':{}},[],journal=self.project)
            lane=next(x for x in board['items'] if x['actor']==holder)
            self.assertTrue(lane['assignment_notices']['items'][0]['message'].startswith(message))
        for token in (owner,contributor):
            page=harness.request('GET','/v1/projects/pp/tasks/'+tid+'/brief',token=token)
            self.assertEqual(200,page.status,page.data)
            self.assertTrue(page.data['assignment_notices']['items'])
        stable=self.rows()
        stale=harness.request('POST',path,body,token=owner,key='stale-assignment-0001')
        self.assertEqual(409,stale.status,stale.data);self.assertEqual(stable,self.rows())
        secondbody=dict(body,expected_assignee=uid,assignee=old,reason='Return to original holder')
        second=harness.request('POST',path,secondbody,token=owner,key='actual-assignment-0002')
        self.assertEqual(200,second.status,second.data)
        stable=self.rows()
        replay=harness.request('POST',path,body,token=owner,key='actual-assignment-0001')
        self.assertEqual(200,replay.status,replay.data);self.assertEqual(first.data,replay.data)
        self.assertEqual(stable,self.rows())
        self.assertEqual(old,next(x for x in self.rows() if x['id']==tid)['assignee'])

        blocked=self.r.bd('update',tid,'--status','blocked','--json');self.assertEqual(0,blocked.returncode,blocked.stderr)
        assigned_blocked=harness.request('POST',path,dict(body,reason='Assign a blocked task without reopening'),token=owner,key='blocked-native-assignment-0001')
        self.assertEqual(200,assigned_blocked.status,assigned_blocked.data)
        row=next(x for x in self.rows() if x['id']==tid);self.assertEqual('blocked',row['status']);self.assertEqual(uid,row['assignee'])
        returned=harness.request('POST',path,dict(secondbody,reason='Return blocked task'),token=owner,key='blocked-native-assignment-0002')
        self.assertEqual(200,returned.status,returned.data)
        closed=self.r.bd('update',tid,'--status','closed','--json');self.assertEqual(0,closed.returncode,closed.stderr)
        reassigned=harness.request('POST',path,dict(body,reason='Closed metadata assignment'),token=owner,key='closed-native-assignment-0001')
        self.assertEqual(200,reassigned.status,reassigned.data)
        closed_rows=self.rows();row=next(x for x in closed_rows if x['id']==tid)
        self.assertEqual('closed',row['status']);self.assertEqual(uid,row['assignee'])
        for holder in (old,uid):
            queue=work.queue(closed_rows,holder,['--mine'],journal=self.project)
            self.assertNotIn(tid,[x['task'] for x in queue['items']])
            self.assertTrue(any(x['task']==tid for x in queue['assignment_notices']['items']))

    def test_unassign_in_progress_with_checkpoint_keeps_the_claim_step_over_http(self):
        self.test_unassign_in_progress_is_open_visible_and_claimable_over_http(with_checkpoint=True)

    def test_unassign_in_progress_is_open_visible_and_claimable_over_http(self, with_checkpoint=False):
        harness, owner = self.web(); old = harness.admin_user['id']
        uid, contributor = self.member(harness, owner, 'unassign-claimant')
        tid = self.task(assignee=old)
        moved = self.r.bd('update', tid, '--status', 'in_progress', '--json')
        self.assertEqual(moved.returncode, 0, moved.stderr)
        if with_checkpoint:
            base = '/v1/projects/pp/tasks/' + tid
            prior = harness.request('GET', base + '/brief', token=owner)
            self.assertEqual(prior.status, 200, prior.data)
            body = dict(prior.data['checkpoint_template']['body'], intent='Finish this task',
                        acceptance='Claim before continuing', summary='Former holder checkpoint',
                        next_action='Former holder action kept as history')
            saved = harness.request('POST', base + '/checkpoints', body, token=owner,
                                    key='unassign-with-former-checkpoint')
            self.assertEqual(saved.status, 201, saved.data)
        result = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
            self.assignment_body(old, None), token=owner, key='unassign-progress-claim')
        self.assertEqual(result.status, 200, result.data)
        row = next(x for x in self.rows() if x['id'] == tid)
        self.assertFalse(row.get('assignee')); self.assertEqual(row['status'], 'open')
        brief = harness.request('GET', '/v1/projects/pp/tasks/' + tid + '/brief', token=contributor)
        self.assertEqual(brief.status, 200, brief.data)
        self.assertEqual(brief.data['review']['next_actor'], 'anyone')
        self.assertIn('Claim ' + tid + ' before starting work', brief.data['next_action'])
        if with_checkpoint:
            self.assertIn('Former holder action kept as history', brief.data['next_action'])
            self.assertIn('STALE CHECKPOINT', brief.data['next_action'])
        available = harness.request('GET', '/v1/projects/pp/tasks?status=open', token=contributor)
        self.assertEqual(available.status, 200, available.data)
        self.assertIn(tid, [item['id'] for item in available.data['items']])
        queue = self.endpoint('work', 'ops', ['--claimable', '--json'])
        self.assertEqual(queue['returncode'], 0, queue)
        self.assertIn(tid, [item['task'] for item in json.loads(queue['stdout'])['items']])
        claim = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/claim', {},
                                token=contributor, key='claim-unassigned-progress')
        self.assertEqual(claim.status, 200, claim.data)
        row = next(x for x in self.rows() if x['id'] == tid)
        self.assertEqual(row['assignee'], uid); self.assertEqual(row['status'], 'in_progress')

    def test_unassign_pending_contribution_requires_flag_and_keeps_progress(self):
        harness, owner = self.web()
        for state in ('awaiting-review', 'changes-requested'):
            tid = self.task(assignee='worker-old')
            moved = self.r.bd('update', tid, '--status', 'in_progress', '--json')
            self.assertEqual(moved.returncode, 0, moved.stderr)
            made = self.contribute(tid, 'worker-old'); self.assertEqual(made['returncode'], 0, made)
            contribution = json.loads(made['stdout'])['comment_id']
            if state == 'changes-requested':
                changed = self.post_review(tid, 'ops', dict(schema_version=1, operation='request-changes',
                    operation_id='unassign-request-' + tid, task=tid, previous=contribution,
                    contribution=contribution, items=[dict(id='unassign-keep-fix', text='Retain review item')]))
                self.assertEqual(changed['returncode'], 0, changed)
            body = self.assignment_body('worker-old', None); path = '/v1/projects/pp/tasks/' + tid + '/assign'
            before = self.rows()
            refused = harness.request('POST', path, body, token=owner, key='unassign-no-flag-' + tid)
            self.assertEqual(refused.status, 409, refused.data); self.assertEqual(before, self.rows())
            allowed = harness.request('POST', path, dict(body, allow_pending_review=True),
                                       token=owner, key='unassign-with-flag-' + tid)
            self.assertEqual(allowed.status, 200, allowed.data)
            row = next(x for x in self.rows() if x['id'] == tid)
            self.assertEqual(row['status'], 'in_progress'); self.assertFalse(row.get('assignee'))
            from review_state import project
            review = project(row, journal=self.project, operators=['ops'])
            self.assertEqual(review['review_state'], state)
            if state == 'changes-requested': self.assertEqual(review['pending_requests'][0]['item'], 'unassign-keep-fix')

    def test_roster_read_completes_while_shared_project_and_authority_locks_are_held(self):
        import fcntl, threading
        from http_service import authority_request, CAP_COORDINATE
        harness, token = self.web()
        principal = harness.service.authenticate(token)
        descriptor = authority_request(principal, 'pp', CAP_COORDINATE, now=harness.service._expiry_now())
        harness.service.store.save()
        done = threading.Event(); answer = {}; error = []
        def read():
            try:
                answer.update(harness.backend._endpoint('assignment-roster', 'pp', harness.admin_user['id'],
                    [json.dumps(dict(offset=0, limit=200))], authority=descriptor, require_authority=True))
            except BaseException as caught: error.append(caught)
            finally: done.set()
        thread = threading.Thread(target=read, daemon=True)
        with (self.project/'.coordination.lock').open('a') as project_lock, Path(str(harness.store.path)+'.lock').open('a') as authority_lock:
            fcntl.flock(project_lock, fcntl.LOCK_SH); fcntl.flock(authority_lock, fcntl.LOCK_SH)
            try:
                thread.start(); concurrent = done.wait(8)
            finally:
                fcntl.flock(authority_lock, fcntl.LOCK_UN); fcntl.flock(project_lock, fcntl.LOCK_UN)
        thread.join(20)
        self.assertTrue(concurrent, 'Read queued behind a shared lock: it still requested an exclusive lock')
        self.assertFalse(error, error); self.assertEqual(answer.get('returncode'), 0, answer)
        self.assertTrue(json.loads(answer['stdout'])['items'])

    def test_epic_assignment_changes_holder_and_preserves_native_type_and_status(self):
        harness, owner = self.web(); old = harness.admin_user['id']
        uid, _ = self.member(harness, owner, 'epic-assignee')
        created = self.r.bd('create', 'Epic holder metadata', '--type', 'epic', '--assignee', old, '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        tid = json.loads(created.stdout)['id']; before = next(x for x in self.rows() if x['id'] == tid)
        assigned = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
            self.assignment_body(old, uid), token=owner, key='assign-native-epic')
        self.assertEqual(assigned.status, 200, assigned.data)
        row = next(x for x in self.rows() if x['id'] == tid)
        self.assertEqual(row['assignee'], uid); self.assertEqual(row['issue_type'], 'epic')
        self.assertEqual(row['status'], before['status'])
        import work
        self.assertFalse(work.claimable('epic', row['status'], None, None, 'none'))

    def assignment_body(self, old, new, **changes):
        return dict(dict(expected_assignee=old,assignee=new,reason='Native boundary test',
                         allow_pending_review=False,allow_held_slot=False),**changes)

    def member(self,harness,owner,name,role='contributor'):
        uid=harness.create_account(owner,name,'native-assignment-password-1')
        member=harness.request('PUT','/v1/projects/pp/members/'+uid,{'role':role},token=owner)
        self.assertEqual(200,member.status,member.data)
        return uid,harness.login(name,'native-assignment-password-1')[0]

    def test_pending_review_and_held_slot_require_separate_flags_and_preserve_both(self):
        self.deployment(review_workflow_writes=True)
        harness,owner=self.web();target=harness.admin_user['id']
        for state in ('awaiting-review','changes-requested'):
            tid=self.task(assignee='worker-old')
            made=self.contribute(tid,'worker-old');self.assertEqual(0,made['returncode'],made)
            contribution=json.loads(made['stdout'])['comment_id']
            if state=='changes-requested':
                changed=self.post_review(tid,'ops',dict(schema_version=1,operation='request-changes',
                    operation_id='assignment-change-'+tid,task=tid,previous=contribution,
                    contribution=contribution,items=[dict(id='required-fix',text='Keep this pending item')]))
                self.assertEqual(0,changed['returncode'],changed)
            held=self.coordinate('worker-old','merge-acquire',tid,'main')
            self.assertTrue(json.loads(held['stdout'])['acquired'])
            try:
                path='/v1/projects/pp/tasks/'+tid+'/assign';base=self.assignment_body('worker-old',target)
                before=self.rows();context=(self.project/'.merge-context.json').read_bytes()
                for review_flag,slot_flag in ((False,False),(True,False),(False,True)):
                    refused=harness.request('POST',path,dict(base,allow_pending_review=review_flag,allow_held_slot=slot_flag),
                        token=owner,key='override-'+tid+'-'+str(review_flag)+'-'+str(slot_flag))
                    self.assertEqual(409,refused.status,refused.data)
                    self.assertIn('explicitly',refused.data['error']['message'])
                    self.assertEqual(before,self.rows());self.assertEqual(context,(self.project/'.merge-context.json').read_bytes())
                assigned=harness.request('POST',path,dict(base,allow_pending_review=True,allow_held_slot=True),
                                         token=owner,key='override-both-'+tid)
                self.assertEqual(200,assigned.status,assigned.data)
                self.assertTrue(assigned.data['review_items_retained']);self.assertTrue(assigned.data['slot_retained'])
                row=next(x for x in self.rows() if x['id']==tid);prior=next(x for x in before if x['id']==tid)
                self.assertEqual(prior.get('comments'),row.get('comments')[:-1]);self.assertEqual(target,row['assignee'])
                self.assertEqual(context,(self.project/'.merge-context.json').read_bytes())
                slot=json.loads(self.coordinate('ops','merge-check')['stdout']);self.assertEqual('worker-old',slot['holder'])
                from review_state import project
                review=project(row,journal=self.project,operators=['ops'])
                self.assertEqual(state,review['review_state'])
                if state=='changes-requested':self.assertEqual('required-fix',review['pending_requests'][0]['item'])
            finally:self.coordinate('worker-old','merge-release')

    def test_partial_native_write_keeps_unknown_identity_and_retry_never_writes_again(self):
        from unittest.mock import patch
        from http_authority import AuthorityConfig
        harness,owner=self.web();old=harness.admin_user['id'];new,_=self.member(harness,owner,'partial-target')
        tid=self.task(assignee=old);path='/v1/projects/pp/tasks/'+tid+'/assign';body=self.assignment_body(old,new)
        original=harness.backend._endpoint;native_run=fixture.endpoint.native.run;answers=[];writes=[];failed=[False]
        def dispatch(argv,*args,**kwargs):
            if 'update' in argv:writes.append('update')
            if 'comments' in argv and 'add' in argv:
                writes.append('comment')
                if not failed[0]:failed[0]=True;raise ValueError('synthetic interruption after native assignee update')
            return native_run(argv,*args,**kwargs)
        def intercepted(action,project,actor,args,attachments=None,**kwargs):
            if action!='task-assign':return original(action,project,actor,args,attachments,**kwargs)
            with harness.store.lock:harness.store.save()
            request=dict(project=project,actor=actor,action=action,args=args,attachments=attachments or {},
                         operation_id=kwargs['operation_id'],authority=kwargs['authority'],route=kwargs['route'])
            config=AuthorityConfig(harness.backend.authority_store,harness.backend.authority_lock,
                                   harness.backend.actor_namespace)
            with patch.object(fixture.endpoint.native,'run',side_effect=dispatch):
                answer=fixture.endpoint.execute(self.root,request,authority_config=config,require_authority=True)
            answers.append(answer);return answer
        before=self.rows()
        with patch.object(harness.backend,'_endpoint',side_effect=intercepted):
            lost=harness.request('POST',path,body,token=owner,key='partial-assignment-0001')
            self.assertEqual(503,lost.status,lost.data);self.assertEqual(124,answers[-1]['returncode'])
            partial=self.rows();row=next(x for x in partial if x['id']==tid)
            self.assertEqual(new,row['assignee']);self.assertEqual(0,row.get('comment_count',0))
            # A later external assignee change must never be compensated/replayed.
            changed=self.r.bd('update',tid,'--assignee',old,'--json');self.assertEqual(0,changed.returncode,changed.stderr)
            stable=self.rows()
            retry=harness.request('POST',path,body,token=owner,key='partial-assignment-0001')
            self.assertEqual(503,retry.status,retry.data);self.assertEqual(124,answers[-1]['returncode'])
            self.assertEqual(stable,self.rows())
        self.assertEqual(['update','comment'],writes)
        self.assertNotEqual(before,partial)

    def test_agent_grant_revocation_and_target_membership_loss_refuse_without_native_effects(self):
        harness,owner=self.web();coord,coordtoken=self.member(harness,owner,'assign-coordinator','coordinator')
        target,_=self.member(harness,owner,'eligible-target')
        created=harness.request('POST','/v1/agents',dict(name='Assignment coordinator',working_directory='/tmp/assignment-coordinator',projects=['pp']),token=coordtoken)
        self.assertEqual(201,created.status,created.data);aid=created.data['agent']['id'];agenttoken=created.data['credential']['secret']
        self.assertEqual(200,harness.request('PUT','/v1/projects/pp/agents/'+aid+'/coordinator',{},token=owner).status)
        tid=self.task(assignee=coord);path='/v1/projects/pp/tasks/'+tid+'/assign';body=self.assignment_body(coord,target)
        assigned=harness.request('POST',path,body,token=agenttoken,key='agent-assignment-0001')
        self.assertEqual(200,assigned.status,assigned.data)
        self.assertEqual(200,harness.request('DELETE','/v1/projects/pp/agents/'+aid+'/coordinator',token=owner).status)
        before=self.rows();retry=harness.request('POST',path,body,token=agenttoken,key='agent-assignment-0001')
        self.assertEqual(403,retry.status,retry.data);self.assertEqual(before,self.rows())
        self.assertEqual(200,harness.request('DELETE','/v1/projects/pp/members/'+target,token=owner).status)
        body=self.assignment_body(target,target)
        refused=harness.request('POST',path,body,token=owner,key='removed-target-noop-0001')
        self.assertEqual(409,refused.status,refused.data);self.assertEqual(before,self.rows())

    def test_assigning_to_own_party_agent_does_not_allow_approval_of_its_work(self):
        self.deployment(review_workflow_writes=True)
        harness,owner=self.web();harness.service.approval_by_another_party=True
        other,other_token=self.member(harness,owner,'independent-owner','owner')
        author,_=self.member(harness,owner,'outside-author')
        agent=harness.request('POST','/v1/agents',dict(name='Owner party agent',working_directory='/tmp/owner-party-agent',projects=['pp']),token=owner)
        self.assertEqual(201,agent.status,agent.data);aid=agent.data['agent']['id']
        tid=self.task(assignee='worker-author')
        made=self.contribute(tid,'worker-author');self.assertEqual(0,made['returncode'],made)
        contribution=json.loads(made['stdout'])['comment_id']
        assigned=harness.request('POST','/v1/projects/pp/tasks/'+tid+'/assign',
            self.assignment_body('worker-author',aid,allow_pending_review=True),token=owner,key='own-party-assignment-0001')
        self.assertEqual(200,assigned.status,assigned.data)
        body=dict(schema_version=1,operation='approve',operation_id='own-party-approval-0001',
                  previous=contribution,contribution=contribution,summary='Reviewed independently')
        before=self.rows();refused=harness.request('POST','/v1/projects/pp/tasks/'+tid+'/reviews',body,token=owner)
        self.assertEqual(403,refused.status,refused.data);self.assertIn('party',refused.data['error']['message'])
        self.assertEqual(before,self.rows())
        approved=harness.request('POST','/v1/projects/pp/tasks/'+tid+'/reviews',dict(body,operation_id='other-party-approval-0001'),token=other_token)
        self.assertEqual(201,approved.status,approved.data)

    def test_the_endpoint_refuses_a_roster_read_without_verified_authority(self):
        """Mutant M4 of the second .211 review: removing the endpoint's own authority
        check on the roster read (assignment_authority in the assignment-roster
        branch of endpoint.execute) is caught by this test and by no other.

        authority_config and require_authority are keyword arguments of execute(),
        not request fields. The actor is a real logged-in CONTRIBUTOR's identity,
        so the generic guard does not answer 401 'Session expired or revoked' or
        'Live authority descriptor required'. Two cases, both refusals that list
        nobody; the second is the one that reaches assignment_authority() and is
        the M4 kill:

        (a) A LIVE descriptor naming the capability the action needs is refused by
            the generic decide() with 126/403 'Project role does not permit this
            operation' -- the contributor lacks coordinate, and that check runs
            before the roster branch.
        (b) With no descriptor the generic guards have nothing to refuse (the
            actor is not an HTTP id, so http_actor_denial is skipped and
            block_mismatch_denial has no block to compare): the answer is the
            roster's own returncode 2 / assignment_status 403. Remove
            assignment_authority() and this case lists the roster and the test
            fails.
        """
        from http_authority import AuthorityConfig, authority_request, CAP_COORDINATE
        harness, owner = self.web()
        contributor, contributor_token = self.member(harness, owner, 'm4-no-coordinate',
                                                     role='contributor')
        principal = harness.service.authenticate(contributor_token)
        harness.service.store.save()
        config = AuthorityConfig(harness.backend.authority_store, harness.backend.authority_lock,
                                 harness.backend.actor_namespace)
        page = [json.dumps(dict(offset=0, limit=200))]
        actor = 'm4-no-coordinate/session'
        # (a) live descriptor, capability the action needs: refused (the generic
        # decide() or the roster's own check), never a 401, never a listing.
        from http_authority import AuthorityDenied
        descriptor = dict(authority_request(principal, 'pp', CAP_COORDINATE,
                                            now=harness.service._expiry_now()),
                          user_id=actor)
        harness.service.store.save()
        try:
            live = fixture.endpoint.execute(self.root, dict(
                project='pp', actor=actor, action='assignment-roster',
                args=page, authority=descriptor),
                authority_config=config, require_authority=True)
            self.assertEqual(2, live['returncode'], live)
            self.assertNotIn('items', json.loads(live.get('stdout') or '{}'))
        except AuthorityDenied as denied:
            # decide() raised inside the roster's own check: still a refusal.
            self.assertNotIn('items', {})
        # (b) no descriptor: the roster's own check refuses. THIS is the M4 kill.
        bare = fixture.endpoint.execute(self.root, dict(
            project='pp', actor=actor, action='assignment-roster',
            args=page),
            authority_config=config, require_authority=True)
        self.assertEqual(2, bare['returncode'], bare)
        self.assertEqual(403, bare.get('assignment_status'), bare)
        self.assertNotIn('items', json.loads(bare.get('stdout') or '{}'))

    def test_forged_canonical_block_and_unconfigured_ssh_cannot_assign(self):
        from unittest.mock import patch
        harness,owner=self.web();old=harness.admin_user['id'];target,_=self.member(harness,owner,'binding-target')
        tid=self.task(assignee=old);body=self.assignment_body(old,target);path='/v1/projects/pp/tasks/'+tid+'/assign'
        original=harness.backend._endpoint
        for field,value in (('capability','tasks.write'),('project','foreign')):
            before=self.rows()
            def forged(action,project,actor,args,attachments=None,**kwargs):
                if action=='task-assign':kwargs['authority']=dict(kwargs['authority'],**{field:value})
                return original(action,project,actor,args,attachments,**kwargs)
            with patch.object(harness.backend,'_endpoint',side_effect=forged):
                refused=harness.request('POST',path,body,token=owner,key='forged-binding-'+field)
            self.assertEqual(403,refused.status,refused.data);self.assertEqual(before,self.rows())
        before=self.rows();payload=dict(body,schema_version=1,task=tid,operation_id='ssh-unconfigured-assignment')
        reply=fixture.endpoint.execute(self.root,dict(project='pp',actor='worker-pretender',action='task-assign',
            args=[json.dumps(payload)],operation_id=payload['operation_id'],
            authority=dict(project='pp',capability='coordinate',via='session',user_id=old,store='/forged/store')))
        self.assertEqual(126,reply['returncode'],reply);self.assertEqual(before,self.rows())
        control=harness.request('POST',path,body,token=owner,key='correct-binding-control')
        self.assertEqual(200,control.status,control.data)

    def test_parallel_assignments_and_claim_race_have_one_native_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        harness,owner=self.web();left,_=self.member(harness,owner,'race-left');right,right_token=self.member(harness,owner,'race-right')
        for claim in (False,True):
            tid=self.task();barrier=Barrier(2);path='/v1/projects/pp/tasks/'+tid
            def assign():
                barrier.wait();return harness.request('POST',path+'/assign',self.assignment_body(None,left),
                                                      token=owner,key='race-left-'+tid)
            def contender():
                barrier.wait()
                if claim:return harness.request('POST',path+'/claim',{},token=right_token,key='race-claim-'+tid)
                return harness.request('POST',path+'/assign',self.assignment_body(None,right),token=owner,key='race-right-'+tid)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(assign),pool.submit(contender)];replies=[x.result(timeout=45) for x in futures]
            self.assertEqual([200,409],sorted(x.status for x in replies),[x.data for x in replies])
            row=next(x for x in self.rows() if x['id']==tid);self.assertIn(row['assignee'],(left,right))
            notices=[c for c in row.get('comments',[]) if c['text'].startswith(task_assignment.PREFIX)]
            if replies[0].status==200:self.assertEqual(1,len(notices));self.assertEqual(left,row['assignee'])
            elif claim:self.assertEqual(0,len(notices));self.assertEqual(right,row['assignee'])
            else:self.assertEqual(1,len(notices));self.assertEqual(right,row['assignee'])

    def test_real_assignment_page_and_copied_python_client_over_native_http(self):
        import shutil
        from http_client import Client
        from test_http_web import run_node_module
        node=shutil.which('node')
        if not node:self.skipTest('Node unavailable; actual page not exercised')
        harness,owner=self.web();old=harness.admin_user['id'];target,_=self.member(harness,owner,'page-target')
        tid=self.task(assignee=old);harness.backend.faults['tasks.assign']=1
        done=run_node_module(self,node,'await import(process.argv[1])',
            (KIT/'tests/web_task_assignment_native.mjs').as_uri(),
            (KIT/'tests/web_dom_shim.mjs').as_uri(),(KIT/'web/js/api.js').as_uri(),
            (KIT/'web/js/views/task.js').as_uri(),'http://127.0.0.1:'+str(harness.port),'pp',owner,tid,old,target)
        self.assertEqual(0,done.returncode,done.stderr[-3500:]);proof=json.loads(done.stdout.strip().splitlines()[-1])
        self.assertTrue(proof['sameKey']);self.assertTrue(proof['sameBody']);self.assertTrue(proof['literal']);self.assertEqual(1,proof['renders'])
        row=next(x for x in self.rows() if x['id']==tid);self.assertEqual(target,row['assignee']);self.assertEqual(1,row['comment_count'])
        client=Client('http://127.0.0.1:'+str(harness.port));client.token=owner
        self.assertTrue(client.assignment_roster('pp',limit=1)['next_cursor'])
        cleared=client.assign_task('pp',tid,target,None,'Unassign after page proof',key='copied-client-unassign-'+tid)
        self.assertTrue(cleared['changed']);self.assertIsNone(cleared['assignee'])
        row=next(x for x in self.rows() if x['id']==tid);self.assertFalse(row.get('assignee'));self.assertEqual(2,row['comment_count'])

    def test_native_literal_comments_and_complete_checkpoint_transport(self):
        import copy
        harness,owner=self.web();uid,token=self.member(harness,owner,'comment-checkpoint-writer')
        tid=self.task(assignee=uid);base='/v1/projects/pp/tasks/'+tid
        literal=['--help','@attachment:0','\ufeffordinary\r\n- item','<img onerror=alert(1)>']
        for index,text in enumerate(literal):
            key='native-comment-'+str(index)
            first=harness.request('POST',base+'/comments',{'text':text},token=token,key=key)
            self.assertEqual(201,first.status,first.data)
            self.assertEqual(text,first.data['comment']['text']);self.assertEqual(uid,first.data['comment']['author'])
            retry=harness.request('POST',base+'/comments',{'text':text},token=token,key=key)
            self.assertEqual(first.data,retry.data)
        row=next(x for x in self.rows() if x['id']==tid);self.assertEqual(literal,[x['text'] for x in row['comments']])
        before=self.rows()
        for text in ('Kind: task-assignment-v1\n{}','\ufeffKind: task-assignment-v99\r\n{}','a\0b','x'*65537):
            refusal=harness.request('POST',base+'/comments',{'text':text},token=token,key='native-refusal-'+str(len(text)))
            self.assertEqual(422,refusal.status,refusal.data)
        self.assertEqual(before,self.rows())
        current=harness.request('GET',base+'/brief',token=token);self.assertEqual(200,current.status,current.data)
        body=copy.deepcopy(current.data['checkpoint_template']['body'])
        items=[dict(id='carry-'+str(i),kind='dependency',text='Explicit remaining item '+str(i),source='native:source-'+str(i)) for i in range(12)]
        body.update(intent='Complete the literal task',acceptance='Every source and open item survives',
                    summary='First native checkpoint',next_action='Resolve one explicit item',open_items=items,
                    source_commit='beca5d69bcc03965f9896412ec93aca0e2d664b5',branch='synthetic/211',
                    lane_state=dict(schema_version=1,task=tid,state='working'))
        first=harness.request('POST',base+'/checkpoints',body,token=token,key='native-checkpoint-0001')
        self.assertEqual(201,first.status,first.data)
        fresh=harness.request('GET',base+'/brief',token=token);self.assertEqual(200,fresh.status,fresh.data)
        template=fresh.data['checkpoint_template'];self.assertEqual(12,template['carried_open_items'])
        self.assertEqual(items,template['body']['open_items'])
        carried=copy.deepcopy(template['body']);carried.update(summary='Resolve item with evidence',next_action='Finish other items')
        carried['open_items']=items[1:];carried['resolved']=[dict(id=items[0]['id'],reason='Checked explicitly',evidence='test:native-item-zero')]
        carried['lane_state']=dict(schema_version=1,task=tid,state='waiting-on-review',waiting_on='reviewer')
        second=harness.request('POST',base+'/checkpoints',carried,token=token,key='native-checkpoint-0002')
        self.assertEqual(201,second.status,second.data)
        replay=harness.request('POST',base+'/checkpoints',carried,token=token,key='native-checkpoint-0002')
        self.assertEqual(second.data,replay.data)
        stable=self.rows()
        same=harness.request('POST',base+'/checkpoints',body,token=token,key='native-old-identical-checkpoint')
        self.assertEqual(201,same.status,same.data);self.assertTrue(same.data['reconciled']);self.assertEqual(stable,self.rows())
        stale=harness.request('POST',base+'/checkpoints',dict(body,summary='Different intent on a stale previous checkpoint'),token=token,key='native-stale-checkpoint')
        self.assertIn(stale.status,(409,422),stale.data);self.assertEqual(stable,self.rows())
        fresh=harness.request('GET',base+'/brief',token=token);self.assertEqual(items[1:],fresh.data['checkpoint_template']['body']['open_items'])

    def test_agent_grant_revoked_after_service_authorization_is_refused_at_native_effect(self):
        from unittest.mock import patch
        harness,owner=self.web();coord,token=self.member(harness,owner,'effect-coordinator','coordinator')
        target,_=self.member(harness,owner,'effect-target')
        created=harness.request('POST','/v1/agents',dict(name='Effect-bound agent',working_directory='/tmp/effect-agent',projects=['pp']),token=token)
        self.assertEqual(201,created.status,created.data);aid=created.data['agent']['id'];secret=created.data['credential']['secret']
        self.assertEqual(200,harness.request('PUT','/v1/projects/pp/agents/'+aid+'/coordinator',{},token=owner).status)
        tid=self.task(assignee=coord);body=self.assignment_body(coord,target);path='/v1/projects/pp/tasks/'+tid+'/assign'
        original=harness.backend._endpoint;answers=[];revoked=[False]
        def revoke_before_effect(action,project,actor,args,attachments=None,**kwargs):
            if action=='task-assign' and not revoked[0]:
                revoked[0]=True
                removed=harness.request('DELETE','/v1/projects/pp/agents/'+aid+'/coordinator',token=owner)
                self.assertEqual(200,removed.status,removed.data)
            answer=original(action,project,actor,args,attachments,**kwargs)
            if action=='task-assign':answers.append(answer)
            return answer
        before=self.rows()
        with patch.object(harness.backend,'_endpoint',side_effect=revoke_before_effect):
            refused=harness.request('POST',path,body,token=secret,key='revoked-before-effect-0001')
        self.assertEqual(403,refused.status,refused.data);self.assertEqual(126,answers[-1]['returncode'])
        self.assertTrue(revoked[0]);self.assertEqual(before,self.rows())
        self.assertEqual(200,harness.request('PUT','/v1/projects/pp/agents/'+aid+'/coordinator',{},token=owner).status)
        control=harness.request('POST',path,body,token=secret,key='regranted-effect-control-0001')
        self.assertEqual(200,control.status,control.data)

    def test_released_older_reader_and_native_backup_restore_preserve_the_notice(self):
        import os,subprocess
        import admin
        old_kit=os.environ.get('ORCHESTRA_ASSIGNMENT_OLD_KIT')
        if not old_kit:self.skipTest('Released beca kit not configured; old-reader/restore proof is unverified')
        old_kit=Path(old_kit)
        head=subprocess.check_output(['git','-C',str(old_kit),'rev-parse','HEAD'],text=True).strip()
        self.assertEqual('beca5d69bcc03965f9896412ec93aca0e2d664b5',head)
        harness,owner=self.web();old=harness.admin_user['id'];target,_=self.member(harness,owner,'backup-target')
        tid=self.task(assignee=old)
        changed=harness.request('POST','/v1/projects/pp/tasks/'+tid+'/assign',self.assignment_body(old,target),
                                token=owner,key='backup-assignment-0001')
        self.assertEqual(200,changed.status,changed.data)
        before=self.rows();row=next(x for x in before if x['id']==tid)
        notice=next(x for x in row['comments'] if x['text'].startswith(task_assignment.PREFIX))
        request=dict(project='pp',actor='older-kit-reader',action='bd',args=['comments',tid,'--json'])
        old_read=subprocess.run([sys.executable,str(old_kit/'endpoint.py'),'--root',str(self.root)],
            input=json.dumps(request),env=admin.environment(self.root),capture_output=True,text=True,timeout=90)
        self.assertEqual(0,old_read.returncode,old_read.stderr)
        envelope=json.loads(old_read.stdout);self.assertEqual(0,envelope['returncode'],envelope)
        comments=json.loads(envelope['stdout']);self.assertTrue(any(c['text']==notice['text'] for c in comments))
        self.assertEqual(before,self.rows())
        # The released kit can accept this newly reserved kind through raw SSH.
        # Its canonical shape/author/hash do not establish a real row transition.
        forged = task_assignment.make_notice(dict(schema_version=1,
            operation_id='rollback-forged-notice', task=tid, expected_assignee=target,
            assignee='forged-holder', reason='Forged on the older kit',
            allow_pending_review=False, allow_held_slot=False), project='pp',
            assigned_by='older-kit-forger', at='2026-10-14T23:05:00+00:00')
        forgery = dict(project='pp', actor='older-kit-forger', action='bd',
            args=['comments', 'add', tid, '@attachment:0', '--json'],
            attachments={'0': {'flag': '--file', 'text': task_assignment.body(forged)}})
        old_write = subprocess.run([sys.executable, str(old_kit/'endpoint.py'), '--root', str(self.root)],
            input=json.dumps(forgery), env=admin.environment(self.root), capture_output=True, text=True, timeout=90)
        self.assertEqual(old_write.returncode, 0, old_write.stderr)
        envelope = json.loads(old_write.stdout); self.assertEqual(envelope['returncode'], 0, envelope)
        current = next(x for x in self.rows() if x['id'] == tid)
        forged_comment = next(c for c in current['comments'] if c['text'] == task_assignment.body(forged))
        self.assertIsNotNone(task_assignment.parse_comment(forged_comment, project='pp', task=tid))
        self.assertEqual(task_assignment.notices(current, 'pp', 'forged-holder')['total'], 0)
        self.assertEqual(current['assignee'], target)
        self.assertTrue(task_assignment.notices(current, 'pp', target)['items'])
        before = self.rows()  # The older-kit forgery is retained as history, never a holder.
        row = next(x for x in before if x['id'] == tid)
        backups=self.root/'backups';backups.mkdir(exist_ok=True)
        init=self.r.bd('backup','init',str(backups/'pp'));self.assertEqual(0,init.returncode,init.stderr)
        def command(script,*args):
            return subprocess.run([sys.executable,str(script),'--root',str(self.root),*args],
                env=admin.environment(self.root),capture_output=True,text=True,timeout=180)
        backup=command(KIT/'admin.py','backup','pp');self.assertEqual(0,backup.returncode,backup.stdout+backup.stderr)
        restore=command(KIT/'admin.py','restore-new','pp','assignmentcopy')
        self.assertEqual(0,restore.returncode,restore.stdout+restore.stderr)
        rows=[json.loads(line) for line in admin.run_bd(self.root,'assignmentcopy',['export','--all']).splitlines() if line.strip()]
        restored=next(x for x in rows if x['id']==tid)
        self.assertEqual(row['assignee'],restored['assignee']);self.assertEqual(row['status'],restored['status'])
        restored_notice=next(c for c in restored['comments'] if c['id']==notice['id'])
        self.assertEqual(notice,restored_notice)
        self.assertIsNone(task_assignment.parse_comment(restored_notice,project='assignmentcopy',task=tid))
        self.assertEqual(task_assignment.notices(restored, 'assignmentcopy', old)['total'], 0)
        self.assertEqual(task_assignment.notices(restored, 'assignmentcopy', target)['total'], 0)
        self.assertIsNotNone(task_assignment.parse_comment(restored_notice,project='pp',task=tid))
        self.assertEqual(before,self.rows())

    def test_a_project_restored_under_a_new_name_assigns_and_reads_its_slot_like_its_source(self):
        """kittrial-5bb.463, through the real restore-new command: the clone keeps the source's
        prefix and its slot `pp-merge-slot`; assigning, and the slot page, answer as on the source."""
        import admin, subprocess
        harness,owner=self.web();old=harness.admin_user['id'];target,_=self.member(harness,owner,'restored-target')
        ordinary=self.task(assignee=old)
        def assign(project,tid,expected,new,key):
            return harness.request('POST','/v1/projects/%s/tasks/%s/assign'%(project,tid),
                                   self.assignment_body(expected,new),token=owner,key=key)
        on_source=assign('pp','pp-merge-slot',None,target,'restored-source-slot-0001')
        self.assertEqual((422,'Assignment cannot change a record anchor or internal row.'),
                         (on_source.status,on_source.data['error']['message']),on_source.data)
        backups=self.root/'backups';backups.mkdir(exist_ok=True)
        init=self.r.bd('backup','init',str(backups/'pp'));self.assertEqual(0,init.returncode,init.stderr)
        def command(*args):
            return subprocess.run([sys.executable,str(KIT/'admin.py'),'--root',str(self.root),*args],
                env=admin.environment(self.root),capture_output=True,text=True,timeout=300)
        made=command('backup','pp');self.assertEqual(0,made.returncode,made.stdout+made.stderr)
        made=command('restore-new','pp','ppnew');self.assertEqual(0,made.returncode,made.stdout+made.stderr)
        # The shape that made the 503: bd's slot in the clone is the source's, by prefix.
        checked=json.loads(admin.run_bd(self.root,'ppnew',['merge-slot','check','--json']))
        self.assertEqual(('pp-merge-slot',True),(checked.get('id'),checked.get('available')),checked)
        self.assertEqual(201,harness.request('POST','/v1/projects',{'project_id':'ppnew','name':'Restored'},token=owner).status)
        self.assertEqual(200,harness.request('PUT','/v1/projects/ppnew/members/'+target,{'role':'contributor'},token=owner).status)
        page=harness.request('GET','/v1/projects/ppnew/merge-slot',None,token=owner)
        self.assertEqual(200,page.status,page.data);self.assertTrue(page.data['available'])
        on_clone=assign('ppnew','pp-merge-slot',None,target,'restored-clone-slot-0001')
        self.assertEqual((422,'Assignment cannot change a record anchor or internal row.'),
                         (on_clone.status,on_clone.data['error']['message']),on_clone.data)
        moved=assign('ppnew',ordinary,old,target,'restored-clone-ordinary-0001')
        self.assertEqual(200,moved.status,moved.data);self.assertEqual(target,moved.data['assignee'])
        rows=[json.loads(line) for line in admin.run_bd(self.root,'ppnew',['export','--all']).splitlines() if line.strip()]
        self.assertEqual(target,next(x for x in rows if x['id']==ordinary)['assignee'])
        # The source is untouched by the clone's assignment.
        self.assertEqual(old,next(x for x in self.rows() if x['id']==ordinary)['assignee'])

    def test_web_agent_display_name_assignment_stores_the_actor_and_says_so(self):
        harness, owner = self.web()
        old = harness.admin_user['id']
        created = harness.request('POST', '/v1/agents',
                                  {'name': 'jj-vscode-1', 'working_directory': '/tmp/jj',
                                   'projects': ['pp']}, token=owner)
        self.assertEqual(201, created.status, created.data)
        agent_id = created.data['agent']['id']
        secret = created.data['credential']['secret']
        tid = self.task(assignee=old)
        reply = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
                                self.assignment_body(old, 'jj-vscode-1'), token=owner,
                                key='assign-by-display-name-0001')
        self.assertEqual(200, reply.status, reply.data)
        self.assertEqual(agent_id, reply.data['assignee'])
        self.assertEqual('jj-vscode-1', reply.data['requested_assignee'])
        self.assertIn(agent_id, reply.data['resolution'])
        row = next(x for x in self.rows() if x['id'] == tid)
        self.assertEqual(agent_id, row['assignee'])
        notice = next(c for c in row['comments'] if c['text'].startswith(task_assignment.PREFIX))
        self.assertEqual(agent_id, task_assignment.parse_comment(notice, project='pp', task=tid)['to'])
        # The agent's own list carries the task, already under its actor id (the write
        # resolved the name, so nothing is left to re-resolve here).
        read = harness.backend.agent_tasks('pp', actor=agent_id)
        self.assertIn(tid, [item['id'] for item in read['tasks']])
        item = next(item for item in read['tasks'] if item['id'] == tid)
        self.assertEqual(agent_id, item.get('assignee'))
        # The agent can contribute to its own row: before this change the raw display name
        # made it a stranger to its own task.
        contribution = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/reviews',
            {'operation': 'contribute', 'schema_version': 1,
             'operation_id': 'agent-contribute-by-name-0001', 'previous': None,
             'repository': 'https://example.invalid/repo.git', 'commit': 'c' * 40,
             'base_commit': 'b' * 40, 'supersedes': None,
             'delivery': {'kind': 'bundle', 'path': 'koopa:/tmp/agent.bundle', 'sha256': 'f' * 64},
             'summary': 'Delivered after the display-name assignment'}, token=secret)
        self.assertIn(contribution.status, (200, 201), contribution.data)
        # A name no actor or agent carries is refused with one sentence, and nothing moves.
        before = self.rows()
        refused = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
                                  self.assignment_body(agent_id, 'no-such-person'), token=owner,
                                  key='assign-unknown-name-0001')
        self.assertEqual(409, refused.status, refused.data)
        self.assertIn('no-such-person', refused.data['error']['message'])
        self.assertEqual(before, self.rows())

    def test_web_assign_a_case_variant_is_refused_not_resolved(self):
        # Kills the M2 mutant through the real web assign route.
        harness, owner = self.web()
        old = harness.admin_user['id']
        created = harness.request('POST', '/v1/agents',
                                  {'name': 'jj-vscode-1', 'projects': ['pp']}, token=owner)
        self.assertEqual(201, created.status, created.data)
        tid = self.task(assignee=old)
        before = self.rows()
        for variant in ('JJ-VSCODE-1', 'jj-vscode-1 '):
            with self.subTest(variant=variant):
                refused = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
                                          self.assignment_body(old, variant), token=owner,
                                          key='assign-case-variant-' + variant.strip())
                # The HTTP validator refuses a value with surrounding whitespace as 422
                # before the endpoint; the case variant reaches the resolver and is a 409.
                # Either way it is refused and nothing is written.
                self.assertIn(refused.status, (409, 422), refused.data)
                self.assertEqual(before, self.rows())

    def test_web_assign_a_known_actor_is_stored_exactly_and_not_rewritten(self):
        harness, owner = self.web()
        old = harness.admin_user['id']
        # The admin account is an actor that has acted (it is the assignee of this row), so
        # it is exact: the write must not carry a resolution note or change the value.
        tid = self.task(assignee=old)
        reply = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
                                self.assignment_body(old, old), token=owner,
                                key='assign-known-actor-0001')
        self.assertEqual(200, reply.status, reply.data)
        self.assertEqual(old, reply.data['assignee'])
        self.assertNotIn('requested_assignee', reply.data)
        self.assertEqual(old, next(x for x in self.rows() if x['id'] == tid)['assignee'])

    def test_web_assign_an_ambiguous_display_name_is_refused_naming_both_actors(self):
        harness, owner = self.web()
        old = harness.admin_user['id']
        first = harness.request('POST', '/v1/agents',
                                {'name': 'jj-vscode-1', 'projects': ['pp']}, token=owner)
        self.assertEqual(201, first.status, first.data)
        second_owner = harness.create_account(owner, 'second-owner', 'second-owner-password-1')
        member = harness.request('PUT', '/v1/projects/pp/members/' + second_owner,
                                 {'role': 'coordinator'}, token=owner)
        self.assertEqual(200, member.status, member.data)
        token = harness.login('second-owner', 'second-owner-password-1')[0]
        second = harness.request('POST', '/v1/agents',
                                 {'name': 'jj-vscode-1', 'projects': ['pp']}, token=token)
        self.assertEqual(201, second.status, second.data)
        tid = self.task(assignee=old)
        before = self.rows()
        refused = harness.request('POST', '/v1/projects/pp/tasks/' + tid + '/assign',
                                  self.assignment_body(old, 'jj-vscode-1'), token=owner,
                                  key='assign-ambiguous-name-0001')
        self.assertEqual(409, refused.status, refused.data)
        message = refused.data['error']['message']
        self.assertIn(first.data['agent']['id'], message)
        self.assertIn(second.data['agent']['id'], message)
        self.assertEqual(before, self.rows())

    def endpoint_assignment_request(self, actor, action, args, *, ssh=False, launch_error=False):
        endpoint = KIT / 'endpoint.py'
        env = dict(os.environ)
        if ssh:
            cmd = [sys.executable, str(KIT / 'ssh_forced_command.py'), '--root', str(self.root),
                   '--endpoint', str(endpoint), '--project', 'pp', '--principal', 'lane:assignment-fixture']
            env['SSH_ORIGINAL_COMMAND'] = shlex.quote(str(endpoint))
        else:
            cmd = [sys.executable, str(endpoint), '--root', str(self.root)]
        request = dict(project='pp', actor=actor, action=action, args=args)
        reply = subprocess.run(cmd, input=json.dumps(request), encoding='utf-8', capture_output=True,
                               env=env, timeout=90)
        if launch_error:
            self.assertEqual(2, reply.returncode, reply.stderr)
            self.assertEqual('', reply.stdout)
            return reply.stderr
        self.assertEqual(0, reply.returncode, reply.stderr)
        return json.loads(reply.stdout)

    def fresh_assignment_session(self, name):
        reply = self.endpoint_assignment_request('register', 'session', [
            'register', '--name', name, '--request-id', str(uuid.uuid4()),
        ], ssh=True)
        self.assertEqual(0, reply['returncode'], reply)
        return json.loads(reply['stdout'])['session']['actor']

    def use_assignment_store(self, store, ssh_actor):
        marker = self.root / 'deployment.private.json'
        self.addCleanup(marker.write_bytes, marker.read_bytes())
        self.deployment(operators=['ops', ssh_actor], http_state=str(store))

    def create_assignment_agent(self, harness, owner, name, project='pp'):
        created = harness.request('POST', '/v1/agents', {
            'name': name, 'projects': [project], 'working_directory': '/home/x/' + name,
        }, token=owner)
        self.assertEqual(201, created.status, created.data)
        return created.data

    def try_assignment(self, route, harness, owner, ssh_actor, task, value):
        if route == 'web':
            answer = harness.request('POST', '/v1/projects/pp/tasks/' + task + '/assign',
                                     self.assignment_body(None, value), token=owner,
                                     key='assignment-' + uuid.uuid4().hex)
            return answer.status == 200, answer.data.get('error', {}).get('message', '')
        actor = ssh_actor if route == 'ssh' else 'ops'
        answer = self.endpoint_assignment_request(
            actor, 'bd', ['update', task, '--assignee', value, '--json'], ssh=route == 'ssh')
        return answer['returncode'] == 0, answer['stderr']

    def test_fresh_checked_in_agent_can_be_assigned_by_id_and_name_from_all_routes(self):
        from http_authority import read_state
        from sessions import used_actors
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        self.assertTrue(harness.store.path.is_file())
        self.assertFalse((self.root / 'http-state.json').exists())
        state_mode = stat.S_IMODE(harness.store.path.stat().st_mode) if os.name != 'nt' else None
        for route in ('host', 'ssh', 'web'):
            for form in ('id', 'name'):
                with self.subTest(route=route, form=form):
                    name = 'first-checkin-' + route + '-' + form
                    created = self.create_assignment_agent(harness, owner, name)
                    aid = created['agent']['id']
                    checked = harness.request('GET', '/v1/agents/me', token=created['credential']['secret'])
                    self.assertEqual(200, checked.status, checked.data)
                    self.assertTrue(checked.data['agent']['last_seen_at'])
                    self.assertTrue(read_state(harness.store.path)['agents'][aid]['last_seen_at'])
                    task = self.task('first assignment through ' + route)
                    self.assertNotIn(aid, used_actors(self.rows()))
                    ok, message = self.try_assignment(route, harness, owner, ssh_actor, task,
                                                      aid if form == 'id' else name)
                    self.assertTrue(ok, message)
                    self.assertEqual(aid, next(row for row in self.rows() if row['id'] == task)['assignee'])
        if state_mode is not None:
            self.assertEqual(state_mode, stat.S_IMODE(harness.store.path.stat().st_mode))

    def test_fresh_registered_session_can_be_assigned_by_id_and_name_from_all_routes(self):
        from sessions import used_actors
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        for route in ('host', 'ssh', 'web'):
            for form in ('id', 'name'):
                with self.subTest(route=route, form=form):
                    name = 'First session ' + route + ' ' + form
                    session = self.fresh_assignment_session(name)
                    task = self.task(name)
                    self.assertNotIn(session, used_actors(self.rows()))
                    ok, message = self.try_assignment(route, harness, owner, ssh_actor, task,
                                                      session if form == 'id' else name)
                    self.assertTrue(ok, message)
                    self.assertEqual(session, next(row for row in self.rows() if row['id'] == task)['assignee'])

    def test_web_agent_self_assignment_uses_the_exact_actor_id(self):
        harness, owner = self.web()
        _, coordinator_token = self.member(harness, owner, 'alias-coordinator', 'coordinator')
        name = 'Assignment coordinator agent'
        created = self.create_assignment_agent(harness, coordinator_token, name)
        agent = created['agent']['id']
        secret = created['credential']['secret']
        granted = harness.request('PUT', '/v1/projects/pp/agents/' + agent + '/coordinator', {}, token=owner)
        self.assertEqual(200, granted.status, granted.data)
        target = self.task('Agent self-assignment')
        url = '/v1/projects/pp/tasks/' + target + '/assign'
        before = self.rows()
        by_name = harness.request('POST', url, self.assignment_body(None, name),
                                  token=secret, key='self-assignment-by-name')
        self.assertEqual(422, by_name.status, by_name.data)
        self.assertIn('Use your exact agent id', by_name.data['error']['message'])
        self.assertEqual(before, self.rows())

        by_id = harness.request('POST', url, self.assignment_body(None, agent),
                                token=secret, key='self-assignment-by-exact-id')
        self.assertEqual(200, by_id.status, by_id.data)
        self.assertEqual(agent, next(row for row in self.rows() if row['id'] == target)['assignee'])

    def test_host_and_ssh_report_that_the_configured_web_roster_is_unreadable(self):
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        missing = self.root / 'missing-assignment-state.json'
        self.assertFalse(missing.exists())
        self.use_assignment_store(missing, ssh_actor)
        target = self.task('Waiting for the roster')
        before = self.rows()
        for route in ('host', 'ssh'):
            with self.subTest(route=route):
                ok, message = self.try_assignment(route, None, None, ssh_actor, target, 'First worker')
                self.assertFalse(ok, message)
                self.assertIn('web roster could not be read', message)
                self.assertNotIn(str(missing), message)
                self.assertEqual(before, self.rows())

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() != 0, 'requires POSIX non-root file permissions')
    def test_host_and_bound_ssh_refuse_a_roster_file_their_os_user_cannot_read(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        store = harness.store.path
        marker = self.root / 'deployment.private.json'
        self.use_assignment_store(store, ssh_actor)
        name = 'assignment-permission-agent'
        agent = self.create_assignment_agent(harness, owner, name)
        store_mode = stat.S_IMODE(store.stat().st_mode)
        target = self.task('Waiting for permission')
        before = self.rows()
        for file in (store, marker):
            with self.subTest(file=file.name):
                mode = stat.S_IMODE(file.stat().st_mode)
                file.chmod(0)
                try:
                    with self.assertRaises(PermissionError):
                        file.read_bytes()
                    for route in ('host', 'ssh'):
                        with self.subTest(route=route):
                            if file == marker and route == 'ssh':
                                message = self.endpoint_assignment_request(ssh_actor, 'bd',
                                    ['update', target, '--assignee', name, '--json'], ssh=True, launch_error=True)
                                self.assertIn('cannot read the installation setting', message)
                            else:
                                ok, message = self.try_assignment(route, harness, owner, ssh_actor, target, name)
                                self.assertFalse(ok, message)
                                self.assertIn('web roster could not be read', message)
                            self.assertNotIn(str(file), message)
                finally:
                    file.chmod(mode)
                self.assertEqual(before, self.rows())
        self.assertEqual(store_mode, stat.S_IMODE(store.stat().st_mode))
        ok, message = self.try_assignment('ssh', harness, owner, ssh_actor, target, agent['agent']['id'])
        self.assertTrue(ok, message)

    def test_ineligible_project_account_keeps_a_shared_display_name_ambiguous(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        name = 'First Assignment Shared'
        account = harness.request('POST', '/v1/accounts', {
            'username': 'shared-assignment-viewer', 'display_name': name,
        }, token=owner)
        self.assertEqual(201, account.status, account.data)
        viewer = account.data['id']
        added = harness.request('PUT', '/v1/projects/pp/members/' + viewer, {'role': 'viewer'}, token=owner)
        self.assertEqual(200, added.status, added.data)
        created = self.create_assignment_agent(harness, owner, name)
        agent = created['agent']['id']
        target = self.task('Unaffected by ambiguous assignment')
        before = self.rows()
        for route in ('host', 'ssh', 'web'):
            with self.subTest(route=route):
                ok, message = self.try_assignment(route, harness, owner, ssh_actor, target, name)
                self.assertFalse(ok, message)
                self.assertIn('More than one actor in this project', message)
                self.assertIn(viewer, message)
                self.assertIn(agent, message)
                self.assertEqual(before, self.rows())

    def test_http_id_shape_requires_an_exact_id_on_host_ssh_and_web(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Exact assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        for identity in ('usr_0123456789abcdef', 'agent_0123456789abcdef'):
            with self.subTest(identity=identity):
                made = self.create_assignment_agent(harness, owner, identity)
                self.assertNotEqual(made['agent']['id'], identity)
                target = self.task('Exact ID lookup')
                before = self.rows()
                for route in ('host', 'ssh', 'web'):
                    with self.subTest(route=route):
                        ok, message = self.try_assignment(route, harness, owner, ssh_actor, target, identity)
                        self.assertFalse(ok, message)
                        self.assertIn('cannot be stored', message)
                        self.assertEqual(before, self.rows())

    def test_disabled_agent_keeps_a_project_display_name_ambiguous(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Collision assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        name = 'Shared disabled agent'
        _, second_owner = self.member(harness, owner, 'disabled-assignment-owner')
        enabled = self.create_assignment_agent(harness, owner, name)['agent']['id']
        disabled = self.create_assignment_agent(harness, second_owner, name)['agent']['id']
        reply = harness.request('POST', '/v1/agents/' + disabled + '/disable', token=second_owner)
        self.assertEqual(200, reply.status, reply.data)
        target = self.task('Ambiguous display name')
        before = self.rows()
        for route in ('host', 'ssh', 'web'):
            with self.subTest(route=route):
                ok, message = self.try_assignment(route, harness, owner, ssh_actor, target, name)
                self.assertFalse(ok, message)
                self.assertIn('More than one actor in this project', message)
                self.assertIn(enabled, message)
                self.assertIn(disabled, message)
                self.assertEqual(before, self.rows())

    def test_native_assignment_resolves_long_short_and_combined_flag_values(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        name = 'assignment-flag-worker'
        agent = self.create_assignment_agent(harness, owner, name)['agent']['id']
        for form in (['--assignee', name], ['--assignee=' + name], ['-a', name],
                     ['-a=' + name], ['-a' + name], ['-qa', name],
                     ['-qa=' + name], ['-qa' + name]):
            with self.subTest(form=form):
                task = self.task('Native assignment flag form')
                reply = self.endpoint_assignment_request(
                    ssh_actor, 'bd', ['update', task, *form, '--json'], ssh=True)
                self.assertEqual(0, reply['returncode'], reply)
                self.assertEqual(agent, next(row for row in self.rows() if row['id'] == task)['assignee'])

    def test_host_non_operator_and_ssh_check_the_last_of_two_assignee_flags(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Repeated assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        eligible = self.create_assignment_agent(harness, owner, 'eligible-repeated-assignment')['agent']['id']
        disabled = self.create_assignment_agent(harness, owner, 'disabled-repeated-assignment')['agent']['id']
        disabled_reply = harness.request('POST', '/v1/agents/' + disabled + '/disable', token=owner)
        self.assertEqual(200, disabled_reply.status, disabled_reply.data)
        task = self.task('Repeated flags leave the holder unchanged', assignee='w1')
        before = self.rows()

        # Native bd keeps the last repeated option if the request reaches it.
        for route, actor in (('host', 'w2'), ('ssh', ssh_actor)):
            for last in (['-a', disabled], ['--assignee=' + disabled]):
                with self.subTest(route=route, flag=last[0].split('=', 1)[0]):
                    reply = self.endpoint_assignment_request(
                        actor, 'bd', ['update', task, '--assignee', eligible, *last, '--json'],
                        ssh=route == 'ssh')
                    self.assertEqual(2, reply['returncode'], reply)
                    self.assertEqual('', reply['stdout'])
                    self.assertEqual(before, self.rows())
                    self.assertIn('not currently eligible', reply['stderr'])

    def test_inactive_and_out_of_project_identities_are_refused_on_all_routes(self):
        harness, owner = self.web()
        ssh_actor = self.fresh_assignment_session('Assignment coordinator')
        self.use_assignment_store(harness.store.path, ssh_actor)
        disabled = self.create_assignment_agent(harness, owner, 'disabled-assignment-agent')['agent']['id']
        disabled_reply = harness.request('POST', '/v1/agents/' + disabled + '/disable', token=owner)
        self.assertEqual(200, disabled_reply.status, disabled_reply.data)
        revoked = self.create_assignment_agent(harness, owner, 'revoked-assignment-agent')
        revoked_actor = revoked['agent']['id']
        revoked_reply = harness.request('POST', '/v1/agents/%s/credentials/%s/revoke' %
                                        (revoked_actor, revoked['credential']['id']), token=owner)
        self.assertEqual(204, revoked_reply.status, revoked_reply.data)
        fixture.admin.add_project(self.root, 'qq')
        registered = harness.request('POST', '/v1/projects', {'project_id': 'qq', 'name': 'Other'}, token=owner)
        self.assertEqual(201, registered.status, registered.data)
        foreign = self.create_assignment_agent(harness, owner, 'foreign-assignment-agent', 'qq')['agent']['id']
        target = self.task('Unchanged assignment')
        before = self.rows()
        for route in ('host', 'ssh', 'web'):
            for value in (disabled, revoked_actor, foreign, 'agent_0000000000000000'):
                with self.subTest(route=route, value=value):
                    ok, message = self.try_assignment(route, harness, owner, ssh_actor, target, value)
                    self.assertFalse(ok, message)
                    self.assertRegex(message, 'cannot be stored|not currently eligible')
                    self.assertEqual(before, self.rows())

if __name__=='__main__':unittest.main()
