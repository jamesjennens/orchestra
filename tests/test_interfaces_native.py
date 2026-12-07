"""Actual HTTP service + canonical endpoint + pinned bd interface/capability workflow."""
import copy
import datetime
import json
import os
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path
sys.path[:0]=[str(Path(__file__).resolve().parents[1]),str(Path(__file__).resolve().parent)]
import test_program_links as fixture
import test_bd_label_aliases as native_fixture
import reference_records as refs
from test_reference_records import acceptance
from test_interfaces import payload
from test_web_records import _valid_cap_propose


@unittest.skipIf(native_fixture.endpoint is None,'native endpoint is POSIX-only')
@unittest.skipIf(native_fixture.BD is None,'requires pinned ORCHESTRA_BD_BIN')
class NativeInterfaceTests(fixture.NativeLinkTests):
    # Do not rerun the inherited unrelated native-link test.
    test_native_a_program_link_from_proposal_to_the_read=None

    def test_http_interface_capability_v2_complete_retirement_and_host_read(self):
        self.deployment(operators=['ops'],coordinator_writes=True,independent_approval=False)
        h=self.harness
        area=self.root/'projects'/'area';area.mkdir()
        init=subprocess.run([str(self.r.bd_path),'init','--server','--external','--server-host','127.0.0.1',
             '--server-port',str(self.runtime.port),'--server-user','root','--prefix','area','--database','area',
             '--skip-agents','--skip-hooks','--non-interactive'],cwd=area,env=native_fixture.admin.environment(self.root),capture_output=True,text=True,timeout=90)
        self.assertEqual(0,init.returncode,init.stderr)
        made=h.request('POST','/v1/projects',{'project_id':'area','name':'Synthetic area'},token=self.owner)
        self.assertEqual(201,made.status,made.data)
        for project,key,text in [('pp','program.area.area','Area: area\nState: in'),
                                 ('area','program.member-of','Program: pp\nState: in')]:
            run=lambda args,project=project:native_fixture.admin.run_bd(self.root,project,['--actor','ops',*args])
            decision=json.loads(run(['create','Join program','--type','decision','--json']))['id']
            body={'schema_version':1,'operation':'draft','operation_id':'native-'+key,'key':key,
                  'title':'Synthetic link','statement':text,'authority':{'type':'decision','id':decision},
                  'owner':'person:maintainer','review_by':(datetime.date.today()+datetime.timedelta(days=90)).isoformat(),
                  'tags':[],'decisions':[],'acceptance_state':'accepted','acceptance':acceptance(decision_id=decision)}
            refs.apply_native(body,'ops',run,self.root/'projects'/project,operator=True,operators=['ops'])
        body=payload(owner_project='area')
        for key in ('operation','operation_id','schema_version','revision','expected_sha256'):body.pop(key,None)
        proposed=h.request('POST','/v1/projects/pp/interfaces',body,token=self.owner,key='native-interface')
        self.assertEqual(201,proposed.status,proposed.data)
        accept={'expected_revision':1,'record_sha256':proposed.data['sha256'],'evidence':'Synthetic review'}
        selected=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',accept,token=self.owner,key='native-interface-accept')
        self.assertEqual(200,selected.status,selected.data)
        read=h.request('GET','/v1/projects/pp/interfaces',token=self.owner)
        self.assertEqual(200,read.status,read.data)
        self.assertTrue(read.data['program_coverage']['complete'])
        self.assertEqual('compatibility-unverified',read.data['items'][0]['compatibility'])
        record=read.data['items'][0]['record']
        import http_client
        sdk=http_client.Client('http://127.0.0.1:%d'%h.port).use_credential(self.owner)
        self.assertEqual(record['sha256'],sdk.get_interface('pp','iface.quotes.v1')['record']['sha256'])
        self.assertEqual(1,len(sdk.list_interfaces('pp',limit=1)['items']))
        # A host key can read its project, but cannot forge the service's readable set.
        with self.assertRaisesRegex(ValueError,'web service'):
            native_fixture.endpoint.execute(self.root,{'project':'pp','actor':'worker','action':'interface',
                'args':['list','--readable','area']},key_projects=frozenset({'pp'}))

        # Interface G1 scope is explicit: an old references grant cannot accept it.
        agent=h.request('POST','/v1/agents',{'name':'Interface reviewer','working_directory':'/synthetic/reviewer',
            'projects':['pp','area'],'scopes':['tasks','records']},token=self.owner)
        self.assertEqual(201,agent.status,agent.data)
        aid=agent.data['agent']['id'];agent_token=agent.data['credential']['secret']
        self.assertEqual(200,h.request('PUT','/v1/projects/pp/agents/'+aid+'/coordinator',{},token=self.owner).status)
        alternate=dict(body,key='iface.other.v1',name='Other interface')
        draft=h.request('POST','/v1/projects/pp/interfaces',alternate,token=self.owner,key='agent-interface-draft')
        self.assertEqual(201,draft.status,draft.data)
        accept_agent={'expected_revision':1,'record_sha256':draft.data['sha256'],'evidence':'Synthetic delegated review'}
        path='/v1/projects/pp/interfaces/iface.other.v1/accept'
        before_agent=self.r.bd('export','--all').stdout
        denied=h.request('POST',path,accept_agent,token=agent_token,key='interface-no-delegation')
        self.assertEqual(403,denied.status,denied.data)
        self.assertEqual(before_agent,self.r.bd('export','--all').stdout)
        for scope,wanted in [(['references'],403),(['interfaces'],200)]:
            delegation={'action':'grant','decision':None,'title':'Synthetic '+scope[0]+' delegation',
                'right':'record-acceptance','grantee':aid,'scope':scope,'escalate':'Anything outside this synthetic test',
                'reason':'Synthetic explicit kind scope'}
            grant=h.request('POST','/v1/projects/pp/delegations',delegation,token=self.owner,key='scope-'+scope[0])
            self.assertEqual(201,grant.status,grant.data)
            result=h.request('POST',path,dict(accept_agent,decision_id=grant.data['decision']),token=agent_token,key='interface-delegation-'+scope[0])
            self.assertEqual(wanted,result.status,result.data)
            if wanted==403:
                # The only new native writes belong to the delegation, not interface acceptance.
                self.assertEqual('draft',h.request('GET','/v1/projects/pp/interfaces/iface.other.v1',token=self.owner).data['lifecycle'])

        cap=_valid_cap_propose('synthetic.consumer')
        cap['interfaces']=[{'iface':'iface:pp/iface.quotes.v1@2','role':'consumes'}]
        created=h.request('POST','/v1/projects/area/capabilities',cap,token=self.owner,key='native-consumer')
        self.assertEqual(201,created.status,created.data)
        accepted=h.request('POST','/v1/projects/area/capabilities/synthetic.consumer/accept',
            {'expected_revision':1,'record_sha256':created.data['sha256'],'evidence':'Synthetic consumer',
             'unverified_pointer_reason':'Synthetic test pointers; no checkout verification claimed'},
            token=self.owner,key='native-consumer-accept')
        self.assertEqual(200,accepted.status,accepted.data)
        # Retirement is a state-only draft reviewed through the normal accept route.
        retirement=dict(body,revision=3,expected_sha256=record['sha256'],state='retired')
        revised=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/revisions',retirement,
                          token=self.owner,key='native-retire-draft')
        self.assertEqual(200,revised.status,revised.data)
        before=self.r.bd('export','--all').stdout
        refused=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',
                          {'expected_revision':3,'record_sha256':revised.data['sha256'],'evidence':'retire'},
                          token=self.owner,key='native-retire-consumer')
        self.assertEqual(409,refused.status,refused.data)
        self.assertIn('current consumers',refused.data['error']['message'])
        self.assertEqual(before,self.r.bd('export','--all').stdout)
        # A program coordinator who cannot read the linked area cannot make the complete-view claim.
        uid=h.create_account(self.owner,'iface-coord','iface-password-1')
        self.assertEqual(200,h.request('PUT','/v1/projects/pp/members/'+uid,{'role':'coordinator'},token=self.owner).status)
        limited=h.login('iface-coord','iface-password-1')[0]
        unauthorized=h.request('POST','/v1/projects/pp/interfaces',dict(body,key='iface.unauthorized.v1'),
                               token=limited,key='native-source-coordination-refused')
        self.assertEqual(409,unauthorized.status,unauthorized.data)
        self.assertIn('coordination',unauthorized.data['error']['message'])
        self.assertEqual(before,self.r.bd('export','--all').stdout)
        hidden=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',
                         {'expected_revision':3,'record_sha256':revised.data['sha256'],'evidence':'hidden'},
                         token=limited,key='native-retire-hidden')
        self.assertEqual(409,hidden.status,hidden.data)
        self.assertEqual(before,self.r.bd('export','--all').stdout)
        # Removing the consumer through a v2 empty declaration allows complete retirement.
        capread=h.request('GET','/v1/projects/area/capabilities/synthetic.consumer',token=self.owner)
        current=capread.data['record']
        withdrawn=dict(cap,revision=current['revision']+1,expected_sha256=current['sha256'],interfaces=[])
        change=h.request('POST','/v1/projects/area/capabilities/synthetic.consumer/revisions',withdrawn,
                         token=self.owner,key='native-consumer-withdraw')
        self.assertEqual(200,change.status,change.data)
        accepted=h.request('POST','/v1/projects/area/capabilities/synthetic.consumer/accept',
             {'expected_revision':change.data['revision'],'record_sha256':change.data['sha256'],
              'evidence':'No consumer remains','unverified_pointer_reason':'Synthetic pointers'},
             token=self.owner,key='native-consumer-withdraw-accept')
        self.assertEqual(200,accepted.status,accepted.data)
        final=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',
                        {'expected_revision':3,'record_sha256':revised.data['sha256'],'evidence':'complete'},
                        token=self.owner,key='native-retire-complete')
        self.assertEqual(200,final.status,final.data)
        self.assertEqual('retired',h.request('GET','/v1/projects/pp/interfaces/iface.quotes.v1',token=self.owner).data['lifecycle'])

        # The configured host operator route shares the native kind and F3 checks.
        decision=json.loads(self.r.bd('create','Synthetic operator interface review','--type','decision','--json').stdout)['id']
        operator_body=payload(operation='draft',operation_id='native-operator-interface',key='iface.operator.v1',
                              acceptance_state='accepted',acceptance=acceptance(decision_id=decision))
        file=self.root/'operator-interface.json';file.write_text(json.dumps(operator_body))
        command=[sys.executable,str(Path(__file__).resolve().parents[1]/'admin.py'),'--root',str(self.root),
                 'interface-apply','pp','--actor','ops','--file',str(file)]
        result=subprocess.run(command,env=native_fixture.admin.environment(self.root),capture_output=True,text=True,timeout=90)
        self.assertEqual(0,result.returncode,result.stderr)
        self.assertEqual('accepted',json.loads(result.stdout)['lifecycle'])
        before_retry=self.r.bd('export','--all').stdout
        retry=subprocess.run(command,env=native_fixture.admin.environment(self.root),capture_output=True,text=True,timeout=90)
        self.assertEqual(0,retry.returncode,retry.stderr)
        self.assertEqual(before_retry,self.r.bd('export','--all').stdout)


class NativeInterfaceAuthorityTests(NativeInterfaceTests):
    test_http_interface_capability_v2_complete_retirement_and_host_read=None

    def test_http_accept_rechecks_live_stored_proposer_and_blocks_payload_owner_takeover(self):
        self.deployment(operators=['ops'],coordinator_writes=True,independent_approval=False)
        h=self.harness
        area=self.root/'projects'/'area';area.mkdir()
        init=subprocess.run([str(self.r.bd_path),'init','--server','--external','--server-host','127.0.0.1',
             '--server-port',str(self.runtime.port),'--server-user','root','--prefix','area','--database','area',
             '--skip-agents','--skip-hooks','--non-interactive'],cwd=area,env=native_fixture.admin.environment(self.root),capture_output=True,text=True,timeout=90)
        self.assertEqual(0,init.returncode,init.stderr)
        made=h.request('POST','/v1/projects',{'project_id':'area','name':'Synthetic area'},token=self.owner)
        self.assertEqual(201,made.status,made.data)
        for project,key,text in [('pp','program.area.area','Area: area\nState: in'),
                                 ('area','program.member-of','Program: pp\nState: in')]:
            run=lambda args,project=project:native_fixture.admin.run_bd(self.root,project,['--actor','ops',*args])
            decision=json.loads(run(['create','Join program','--type','decision','--json']))['id']
            body={'schema_version':1,'operation':'draft','operation_id':'native-'+key,'key':key,
                  'title':'Synthetic link','statement':text,'authority':{'type':'decision','id':decision},
                  'owner':'person:maintainer','review_by':(datetime.date.today()+datetime.timedelta(days=90)).isoformat(),
                  'tags':[],'decisions':[],'acceptance_state':'accepted','acceptance':acceptance(decision_id=decision)}
            refs.apply_native(body,'ops',run,self.root/'projects'/project,operator=True,operators=['ops'])
        body=payload(owner_project='area')
        for key in ('operation','operation_id','schema_version','revision','expected_sha256'):body.pop(key,None)

        uid=h.create_account(self.owner,'stored-proposer','stored-password-1')
        for project in ('pp','area'):
            self.assertEqual(200,h.request('PUT','/v1/projects/'+project+'/members/'+uid,
                {'role':'coordinator'},token=self.owner).status)
        token=h.login('stored-proposer','stored-password-1')[0]
        proposed=h.request('POST','/v1/projects/pp/interfaces',body,token=token,key='live-stored-proposer')
        self.assertEqual(201,proposed.status,proposed.data)
        before=h.request('GET','/v1/projects/pp/interfaces/iface.quotes.v1',token=self.owner).data
        stolen=dict(body,revision=2,expected_sha256=proposed.data['sha256'],owner_project='pp')
        refused=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/revisions',stolen,
            token=self.owner,key='take-over-owner')
        self.assertEqual(409,refused.status,refused.data)
        after=h.request('GET','/v1/projects/pp/interfaces/iface.quotes.v1',token=self.owner).data
        self.assertEqual(before['proposed'],after['proposed'])
        self.assertEqual(200,h.request('PUT','/v1/projects/area/members/'+uid,
            {'role':'contributor'},token=self.owner).status)
        accept={'expected_revision':1,'record_sha256':proposed.data['sha256'],'evidence':'live check'}
        refused=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',accept,
            token=self.owner,key='demoted-source-proposer')
        self.assertEqual(409,refused.status,refused.data)
        self.assertIn('proposer',str(refused.data))
        self.assertEqual('draft',h.request('GET','/v1/projects/pp/interfaces/iface.quotes.v1',token=self.owner).data['lifecycle'])
        self.assertEqual(200,h.request('PUT','/v1/projects/area/members/'+uid,
            {'role':'coordinator'},token=self.owner).status)
        accepted=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',accept,
            token=self.owner,key='restored-source-proposer')
        self.assertEqual(200,accepted.status,accepted.data)


class NativeInterfaceConcurrencyTests(NativeInterfaceTests):
    test_http_interface_capability_v2_complete_retirement_and_host_read=None

    def test_http_interface_and_v1_capability_routes_finish_in_seconds_in_both_orders(self):
        self.deployment(operators=['ops'],coordinator_writes=True,independent_approval=False)
        h=self.harness
        area=self.root/'projects'/'area';area.mkdir()
        init=subprocess.run([str(self.r.bd_path),'init','--server','--external','--server-host','127.0.0.1',
             '--server-port',str(self.runtime.port),'--server-user','root','--prefix','area','--database','area',
             '--skip-agents','--skip-hooks','--non-interactive'],cwd=area,env=native_fixture.admin.environment(self.root),capture_output=True,text=True,timeout=90)
        self.assertEqual(0,init.returncode,init.stderr)
        made=h.request('POST','/v1/projects',{'project_id':'area','name':'Synthetic area'},token=self.owner)
        self.assertEqual(201,made.status,made.data)
        for project,key,text in [('pp','program.area.area','Area: area\nState: in'),
                                 ('area','program.member-of','Program: pp\nState: in')]:
            run=lambda args,project=project:native_fixture.admin.run_bd(self.root,project,['--actor','ops',*args])
            decision=json.loads(run(['create','Join program','--type','decision','--json']))['id']
            body={'schema_version':1,'operation':'draft','operation_id':'native-'+key,'key':key,
                  'title':'Synthetic link','statement':text,'authority':{'type':'decision','id':decision},
                  'owner':'person:maintainer','review_by':(datetime.date.today()+datetime.timedelta(days=90)).isoformat(),
                  'tags':[],'decisions':[],'acceptance_state':'accepted','acceptance':acceptance(decision_id=decision)}
            refs.apply_native(body,'ops',run,self.root/'projects'/project,operator=True,operators=['ops'])
        body=payload(owner_project='area')
        for key in ('operation','operation_id','schema_version','revision','expected_sha256'):body.pop(key,None)

        import concurrent.futures,time,threading
        for number,first in enumerate(('interface','capability')):
            with self.subTest(first=first):
                interface_body=dict(body,key='iface.concurrent%d.v1'%number)
                cap_body=_valid_cap_propose('synthetic.concurrent%d'%number)
                self.assertNotIn('interfaces',cap_body)
                started=threading.Event()
                def post(kind):
                    if kind==first:started.set()
                    if kind=='interface':
                        return h.request('POST','/v1/projects/pp/interfaces',interface_body,
                            token=self.owner,key='concurrent-interface-'+str(number))
                    return h.request('POST','/v1/projects/area/capabilities',cap_body,
                        token=self.owner,key='concurrent-capability-'+str(number))
                before=time.monotonic()
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    one=pool.submit(post,first);self.assertTrue(started.wait(2))
                    two=pool.submit(post,'capability' if first=='interface' else 'interface')
                    responses=[one.result(timeout=15),two.result(timeout=15)]
                self.assertLess(time.monotonic()-before,15,'the two routes formed a lock cycle')
                for response in responses:self.assertEqual(201,response.status,response.data)


class NativeProgramViewInterfacesBase(NativeInterfaceTests):
    """kittrial-5bb.467 r2: the program view's interfaces section through the real stack (real bd + Dolt, the real
    HTTP service, the canonical endpoint subprocess), not the in-process backend that never supplies interfaces."""
    test_http_interface_capability_v2_complete_retirement_and_host_read=None

    def build_program(self,ghost=True):
        """Program pp with an accepted interface owned by north; areas ghost (no project), north and south, both
        linked and each with an accepted capability consuming it; viewer 'rita' reads pp and north, not south;
        'rhea' also reads south. One test per class: the real bd runtime is built once per class."""
        self.deployment(operators=['ops'],coordinator_writes=True,independent_approval=False)
        h=self.harness
        for name in ('north','south'):
            folder=self.root/'projects'/name;folder.mkdir()
            init=subprocess.run([str(self.r.bd_path),'init','--server','--external','--server-host','127.0.0.1',
                 '--server-port',str(self.runtime.port),'--server-user','root','--prefix',name,'--database',name,
                 '--skip-agents','--skip-hooks','--non-interactive'],cwd=folder,
                 env=native_fixture.admin.environment(self.root),capture_output=True,text=True,timeout=90)
            self.assertEqual(0,init.returncode,init.stderr)
            made=h.request('POST','/v1/projects',{'project_id':name,'name':'Synthetic '+name},token=self.owner)
            self.assertEqual(201,made.status,made.data)
        links=[('pp','program.area.ghost','Area: ghost\nState: in')] if ghost else []
        for name in ('north','south'):
            links+=[('pp','program.area.'+name,'Area: %s\nState: in'%name),
                    (name,'program.member-of','Program: pp\nState: in')]
        for project,key,text in links:
            run=lambda args,project=project:native_fixture.admin.run_bd(self.root,project,['--actor','ops',*args])
            decision=json.loads(run(['create','Join program','--type','decision','--json']))['id']
            body={'schema_version':1,'operation':'draft','operation_id':'native-%s-%s'%(project,key),'key':key,
                  'title':'Synthetic link','statement':text,'authority':{'type':'decision','id':decision},
                  'owner':'person:maintainer','review_by':(datetime.date.today()+datetime.timedelta(days=90)).isoformat(),
                  'tags':[],'decisions':[],'acceptance_state':'accepted','acceptance':acceptance(decision_id=decision)}
            refs.apply_native(body,'ops',run,self.root/'projects'/project,operator=True,operators=['ops'])
        body=payload(owner_project='north')
        for key in ('operation','operation_id','schema_version','revision','expected_sha256'):body.pop(key,None)
        proposed=h.request('POST','/v1/projects/pp/interfaces',body,token=self.owner,key='gate-interface')
        self.assertEqual(201,proposed.status,proposed.data)
        selected=h.request('POST','/v1/projects/pp/interfaces/iface.quotes.v1/accept',
            {'expected_revision':1,'record_sha256':proposed.data['sha256'],'evidence':'Synthetic review'},
            token=self.owner,key='gate-interface-accept')
        self.assertEqual(200,selected.status,selected.data)
        for name in ('north','south'):
            cap=_valid_cap_propose('synthetic.'+name)
            cap['interfaces']=[{'iface':'iface:pp/iface.quotes.v1@1','role':'consumes'}]
            created=h.request('POST','/v1/projects/%s/capabilities'%name,cap,token=self.owner,key='gate-cap-'+name)
            self.assertEqual(201,created.status,created.data)
            accepted=h.request('POST','/v1/projects/%s/capabilities/synthetic.%s/accept'%(name,name),
                {'expected_revision':1,'record_sha256':created.data['sha256'],'evidence':'Synthetic consumer',
                 'unverified_pointer_reason':'Synthetic test pointers; no checkout verification claimed'},
                token=self.owner,key='gate-cap-accept-'+name)
            self.assertEqual(200,accepted.status,accepted.data)
        tokens={};self.uids={}
        for who,projects in (('rita',('pp','north')),('rhea',('pp','north','south'))):
            uid=h.create_account(self.owner,who,who+'-password-1');self.uids[who]=uid
            for project in projects:
                self.assertEqual(200,h.request('PUT','/v1/projects/%s/members/%s'%(project,uid),{'role':'viewer'},
                                               token=self.owner).status)
            tokens[who]=h.login(who,who+'-password-1')[0]
        return tokens

    def interfaces_of(self,token,query=''):
        answer=self.harness.request('GET','/v1/projects/pp/program'+query,token=token)
        self.assertEqual(200,answer.status,answer.data)
        return answer.data['interfaces']

    @staticmethod
    def consumers(section):
        return {use['area'] for row in section.get('items') or [] for use in row['consumers']}


class NativeInterfaceBreakingDecisionTests(NativeProgramViewInterfacesBase):
    def test_http_breaking_by_decision_round_trips_through_the_native_register(self):
        self.build_program(ghost=False)
        key = 'iface.quotes-draft.v1'
        base = '/v1/projects/pp/interfaces'
        h = self.harness
        decision = json.loads(self.r.bd('create', 'Allow synthetic draft change',
                                        '--type', 'decision', '--json').stdout)['id']
        initial = payload(key=key, owner_project='north')
        for field in ('operation', 'operation_id', 'schema_version', 'revision', 'expected_sha256'):
            initial.pop(field)
        proposal = h.request('POST', base, initial, token=self.owner, key='draft-key-initial')
        self.assertEqual(201, proposal.status, proposal.data)
        path = base + '/' + key
        accepted = h.request('POST', path + '/accept', {
            'expected_revision': 1, 'record_sha256': proposal.data['sha256'], 'evidence': 'Synthetic initial review',
        }, token=self.owner, key='draft-key-initial-accept')
        self.assertEqual(200, accepted.status, accepted.data)
        change = {'rule': 'additive-within-major', 'change': 'breaking-by-decision'}
        revision = dict(
            initial, compatibility=change, decision_record=decision, expected_revision=2,
            expected_sha256=accepted.data['sha256'])
        before = self.r.bd('export', '--all').stdout
        refused = h.request('POST', path + '/revisions', revision, token=self.owner, key='draft-key-breaking')
        self.assertEqual(409, refused.status, refused.data)
        self.assertIn('interface_breaking_writes', str(refused.data))
        self.assertEqual(before, self.r.bd('export', '--all').stdout)
        admin_py = Path(__file__).resolve().parents[1] / 'admin.py'

        def switch(action, actor='ops'):
            return subprocess.run([sys.executable, str(admin_py), '--root', str(self.root),
                                   'interface-breaking-writes', action, '--actor', actor],
                                  env=native_fixture.admin.environment(self.root), capture_output=True,
                                  text=True, timeout=30)

        denied = switch('on', actor='unlisted')
        self.assertNotEqual(0, denied.returncode)
        self.assertIn('operator', denied.stderr)
        status = switch('status')
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertFalse(json.loads(status.stdout)['interface_breaking_writes'])
        enabled = switch('on')
        self.assertEqual(0, enabled.returncode, enabled.stderr)
        self.assertTrue(json.loads(enabled.stdout)['interface_breaking_writes'])
        revised = h.request('POST', path + '/revisions', revision, token=self.owner, key='draft-key-breaking')
        self.assertEqual(200, revised.status, revised.data)
        disabled = switch('off')
        self.assertEqual(0, disabled.returncode, disabled.stderr)
        self.assertFalse(json.loads(disabled.stdout)['interface_breaking_writes'])
        response = h.request('GET', path, token=self.owner)
        self.assertEqual(200, response.status, response.data)
        self.assertEqual(decision, response.data['proposed']['decision_record'])
        self.assertEqual(change, response.data['proposed']['compatibility'])
        self.assertNotIn('decision_record', response.data['record'])


class NativeHostBreakingDecisionTests(NativeProgramViewInterfacesBase):
    def test_interface_apply_writes_a_breaking_draft_with_the_switch_on(self):
        import interface_records as ir

        self.build_program(ghost=False)
        admin_py = Path(__file__).resolve().parents[1] / 'admin.py'
        state = str(self.harness.service.store.path)
        body_path = self.root / 'breaking-host-interface.json'
        key = 'iface.host-quotes-draft.v1'
        decision = json.loads(self.r.bd('create', 'Allow synthetic host draft change',
                                        '--type', 'decision', '--json').stdout)['id']

        def admin(*args):
            result = subprocess.run([sys.executable, str(admin_py), '--root', str(self.root), *args],
                                    env=native_fixture.admin.environment(self.root), capture_output=True,
                                    text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stderr)
            return json.loads(result.stdout)

        def apply(body):
            body_path.write_text(json.dumps(body), encoding='utf-8')
            return admin('interface-apply', 'pp', '--actor', 'ops', '--file', str(body_path), '--state', state)

        initial = apply(payload(operation='draft', operation_id='host-breaking-initial', key=key,
                                owner_project='north', acceptance_state='accepted',
                                acceptance=acceptance(decision_id=decision)))
        self.assertEqual('accepted', initial['lifecycle'])
        enabled = admin('interface-breaking-writes', 'on', '--actor', 'ops')
        self.assertTrue(enabled['interface_breaking_writes'])

        change = {'rule': 'additive-within-major', 'change': 'breaking-by-decision'}
        revision = initial['revision'] + 1
        written = apply(payload(operation='revise', operation_id='host-breaking-revise', key=key,
                                owner_project='north', revision=revision, expected_sha256=initial['sha256'],
                                compatibility=change, decision_record=decision))
        self.assertEqual((initial['native_id'], revision, 'draft'),
                         (written['native_id'], written['revision'], written['lifecycle']))
        row, = json.loads(self.r.bd('show', written['native_id'], '--include-comments', '--json').stdout)
        record = ir.KIND.existing_revisions(row)[revision]
        self.assertEqual(change, record['compatibility'])
        self.assertEqual(decision, record['decision_record'])
        self.assertEqual(written['sha256'], record['sha256'])


class NativeProgramViewInterfacesGateTests(NativeProgramViewInterfacesBase):
    def test_program_view_interfaces_gate_through_the_real_stack(self):
        # No ghost here: a linked area with no project makes every read incomplete, even the owner's.
        tokens=self.build_program(ghost=False)
        import program_isolation
        reader=self.interfaces_of(tokens['rita'])
        self.assertEqual('ok',reader['state'],reader)
        self.assertIn('north',self.consumers(reader))
        self.assertNotIn('south',json.dumps(reader))
        self.assertFalse(reader['complete'])
        program_isolation.assert_interfaces_section_hidden(self,reader,{'south','ghost'},'reader of north')
        wide=self.interfaces_of(self.owner)
        self.assertEqual('ok',wide['state'],wide)
        self.assertLessEqual({'north','south'},self.consumers(wide))
        self.assertTrue(wide['complete'],wide)


class NativeProgramViewInterfacesOffPageTests(NativeProgramViewInterfacesBase):
    def test_offpage_area_losing_its_right_mid_read_is_not_named(self):
        tokens=self.build_program()
        import http_service,http_auth
        # The areas page orders ghost, north, south: limit=2 leaves south off the page.
        page=self.harness.request('GET','/v1/projects/pp/program?limit=2',token=tokens['rhea'])
        self.assertEqual(200,page.status,page.data)
        self.assertEqual(['ghost','north'],[row['area'] for row in page.data['areas']['items']])
        before=page.data['interfaces']
        self.assertIn('south',self.consumers(before),'south is read before its right is lost')
        service=self.harness.service
        real=service.coordinators_of
        def lose_south(principal,area):
            if area=='south':raise http_auth.forbidden('right lost during the read')
            return real(principal,area)
        stale=http_service.ApiHandler._readable_projects
        seen=[]
        def stale_set(handler,principal):
            seen.append(1);return list(stale(handler,principal))
        with unittest.mock.patch.object(service,'coordinators_of',side_effect=lose_south), \
             unittest.mock.patch.object(http_service.ApiHandler,'_readable_projects',stale_set):
            answer=self.harness.request('GET','/v1/projects/pp/program?limit=2',token=tokens['rhea'])
        self.assertTrue(seen)
        self.assertEqual(200,answer.status,answer.data)
        self.assertNotIn('south',json.dumps(answer.data['interfaces']))
        self.assertIn('north',self.consumers(answer.data['interfaces']))


class NativeProgramViewInterfacesUnsettledTests(NativeProgramViewInterfacesBase):
    def test_rights_lost_on_every_read_make_the_section_unsettled(self):
        tokens=self.build_program()
        import http_service,http_auth
        service=self.harness.service
        real=service.coordinators_of
        def lose_south(principal,area):
            if area=='south':raise http_auth.forbidden('right lost during the read')
            return real(principal,area)
        backend=self.harness.backend
        real_program=backend.program
        def stale_program(*args,readable=(),**more):
            # Every attempt is read with south still in the set, as if its right were lost again each time.
            return real_program(*args,readable=sorted({*readable,'south'}),**more)
        with unittest.mock.patch.object(service,'coordinators_of',side_effect=lose_south), \
             unittest.mock.patch.object(backend,'program',stale_program):
            answer=self.harness.request('GET','/v1/projects/pp/program?limit=2',token=tokens['rhea'])
        self.assertEqual(200,answer.status,answer.data)
        self.assertEqual('unsettled',answer.data['interfaces']['state'])
        self.assertNotIn('south',json.dumps(answer.data['interfaces']))


class NativeProgramViewInterfacesFlagsTests(NativeProgramViewInterfacesBase):
    def test_an_unused_offpage_area_losing_its_right_mid_read_decides_no_flag(self):
        """kittrial-5bb.467 r3 (review of r2, Sol, 02:37Z): an area need not be named to shape the section. south
        consumes nothing, sits off the areas page, and still decides `complete` and the absence flags. Its reader's
        membership is removed through the real route while the read is in flight; the answer must not keep a
        complete view or a flag built with south's snapshot."""
        tokens=self.build_program(ghost=False)
        h=self.harness
        capread=h.request('GET','/v1/projects/south/capabilities/synthetic.south',token=self.owner)
        current=capread.data['record']
        cap=_valid_cap_propose('synthetic.south')
        empty=dict(cap,revision=current['revision']+1,expected_sha256=current['sha256'],interfaces=[])
        change=h.request('POST','/v1/projects/south/capabilities/synthetic.south/revisions',empty,
                         token=self.owner,key='flags-south-empty')
        self.assertEqual(200,change.status,change.data)
        accepted=h.request('POST','/v1/projects/south/capabilities/synthetic.south/accept',
             {'expected_revision':change.data['revision'],'record_sha256':change.data['sha256'],
              'evidence':'south consumes nothing','unverified_pointer_reason':'Synthetic pointers'},
             token=self.owner,key='flags-south-empty-accept')
        self.assertEqual(200,accepted.status,accepted.data)
        page=h.request('GET','/v1/projects/pp/program?limit=1',token=tokens['rhea'])
        self.assertEqual(200,page.status,page.data)
        self.assertEqual(['north'],[row['area'] for row in page.data['areas']['items']])
        before=page.data['interfaces']
        self.assertEqual(['north'],sorted(self.consumers(before)))
        self.assertTrue(before['complete'],before)          # rhea reads both areas: the baseline is complete
        backend=h.backend
        real=backend.program
        removed=[]
        def remove_south_during_the_read(*args,**more):
            answer=real(*args,**more)
            if not removed:
                gone=h.request('DELETE','/v1/projects/south/members/'+self.uids['rhea'],None,token=self.owner)
                removed.append(gone.status)
            return answer
        with unittest.mock.patch.object(backend,'program',remove_south_during_the_read):
            answer=h.request('GET','/v1/projects/pp/program?limit=1',token=tokens['rhea'])
        self.assertEqual([200],removed)
        self.assertEqual(200,answer.status,answer.data)
        section=answer.data['interfaces']
        self.assertFalse(section.get('complete'),section)
        self.assertNotIn('no-provider',json.dumps(section))
        self.assertNotIn('south',json.dumps(section))
        after=h.request('GET','/v1/projects/pp/program?limit=1',token=tokens['rhea']).data['interfaces']
        self.assertEqual((after.get('complete'),[r['flags'] for r in after['items']]),
                         (section.get('complete'),[r['flags'] for r in section['items']]))


class NativeHostOperatorInterfaceReviseTests(NativeInterfaceTests):
    """kittrial-pscp: end-to-end real-bd + admin.py interface-apply host operator revise & authority checks."""
    test_http_interface_capability_v2_complete_retirement_and_host_read=None

    def test_host_operator_revise_attribution_refusals_acceptance_and_concurrency_over_real_bd(self):
        import concurrent.futures, time
        import interface_records as ir
        self.deployment(operators=['ops', 'ops2'], coordinator_writes=True, independent_approval=False)
        h = self.harness
        area = self.root / 'projects' / 'area'
        area.mkdir()
        init = subprocess.run(
            [str(self.r.bd_path), 'init', '--server', '--external', '--server-host', '127.0.0.1',
             '--server-port', str(self.runtime.port), '--server-user', 'root', '--prefix', 'area', '--database', 'area',
             '--skip-agents', '--skip-hooks', '--non-interactive'],
            cwd=area, env=native_fixture.admin.environment(self.root), capture_output=True, text=True, timeout=90)
        self.assertEqual(0, init.returncode, init.stderr)
        made = h.request('POST', '/v1/projects', {'project_id': 'area', 'name': 'Synthetic area'}, token=self.owner)
        self.assertEqual(201, made.status, made.data)
        for project, key, text in [('pp', 'program.area.area', 'Area: area\nState: in'),
                                   ('area', 'program.member-of', 'Program: pp\nState: in')]:
            run = lambda args, project=project: native_fixture.admin.run_bd(self.root, project, ['--actor', 'ops', *args])
            decision = json.loads(run(['create', 'Join program', '--type', 'decision', '--json']))['id']
            body = {'schema_version': 1, 'operation': 'draft', 'operation_id': 'native-pscp-' + key, 'key': key,
                    'title': 'Synthetic link', 'statement': text, 'authority': {'type': 'decision', 'id': decision},
                    'owner': 'person:maintainer',
                    'review_by': (datetime.date.today() + datetime.timedelta(days=90)).isoformat(),
                    'tags': [], 'decisions': [], 'acceptance_state': 'accepted', 'acceptance': acceptance(decision_id=decision)}
            refs.apply_native(body, 'ops', run, self.root / 'projects' / project, operator=True, operators=['ops', 'ops2'])

        state_file = str(h.service.store.path)
        admin_py = str(Path(__file__).resolve().parents[1] / 'admin.py')

        def run_apply(body, actor='ops', use_state=True, name='payload.json', timeout=60):
            fpath = self.root / name
            fpath.write_text(json.dumps(body), encoding='utf-8')
            cmd = [sys.executable, admin_py, '--root', str(self.root),
                   'interface-apply', 'pp', '--actor', actor, '--file', str(fpath)]
            if use_state:
                cmd += ['--state', state_file]
            return subprocess.run(cmd, env=native_fixture.admin.environment(self.root),
                                  capture_output=True, text=True, timeout=timeout)

        def pp_rows():
            return [json.loads(line) for line in self.r.bd('export', '--all').stdout.splitlines() if line.strip()]

        def receipt_files():
            jdir = self.root / 'projects' / 'pp' / '.interface-requests'
            return {p.name: p.read_bytes() for p in sorted(jdir.glob('*.json'))} if jdir.is_dir() else {}

        # 1. Create direct-accepted rev 1 via admin.py interface-apply.
        decision1 = json.loads(self.r.bd('create', 'Host rev 1 decision', '--type', 'decision', '--json').stdout)['id']
        v1_body = payload(operation='draft', operation_id='pscp-host-v1', key='iface.hostops.v1',
                          owner_project='area', acceptance_state='accepted', acceptance=acceptance(decision_id=decision1))
        r1 = run_apply(v1_body, actor='ops', name='v1.json')
        self.assertEqual(0, r1.returncode, r1.stderr)
        v1_out = json.loads(r1.stdout)
        self.assertEqual((1, 'accepted'), (v1_out['revision'], v1_out['lifecycle']))
        self.assertNotIn('attribution', v1_out)

        # 2. Host draft on existing key (both rev=2 and rev=1) refuses naming admin.py interface-apply operation "revise".
        before_rows = self.r.bd('export', '--all').stdout
        before_receipts = receipt_files()
        for idx, bad_draft in enumerate([
            dict(v1_body, operation_id='pscp-dup-draft-r2', revision=2),
            dict(v1_body, operation_id='pscp-dup-draft-r1', revision=1, meaning='Different v1'),
        ]):
            bad_res = run_apply(bad_draft, actor='ops', name='bad-draft-%d.json' % idx)
            self.assertNotEqual(0, bad_res.returncode)
            self.assertIn('admin.py interface-apply with operation "revise"', bad_res.stderr)
        self.assertEqual(before_rows, self.r.bd('export', '--all').stdout)
        self.assertEqual(before_receipts, receipt_files())

        # 3. Valid rev 2 payload template + red refusals (missing key, unlisted actor, author/F3 fields, area swap, stale hash).
        v2_body = payload(operation='revise', operation_id='pscp-host-v2', key='iface.hostops.v1',
                          revision=2, expected_sha256=v1_out['sha256'], owner_project='area',
                          compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                          meaning='Additive host rev 2 on behalf of area')
        for label, bad_actor, bad_body, expected_err in [
            ('missing-key', 'ops', dict(v2_body, key='iface.doesnotexist.v1', operation_id='pscp-missing'), 'Unknown interface key'),
            ('unlisted-actor', 'outsider', dict(v2_body, operation_id='pscp-unlisted'), 'configured operator'),
            ('injected-author', 'ops', dict(v2_body, operation_id='pscp-author', author='ops'), 'unknown field'),
            ('injected-f3', 'ops', dict(v2_body, operation_id='pscp-f3', acceptance_state='accepted',
                                        acceptance=acceptance(decision_id=decision1)), 'never caller-supplied'),
            ('area-swap', 'ops', dict(v2_body, operation_id='pscp-swap', owner_project='pp'), 'defining area'),
            ('stale-hash', 'ops', dict(v2_body, operation_id='pscp-stale', expected_sha256='0' * 64), 'expected_sha256'),
        ]:
            with self.subTest(refusal=label):
                res = run_apply(bad_body, actor=bad_actor, name='refuse-%s.json' % label)
                self.assertNotEqual(0, res.returncode, res.stdout)
                self.assertIn(expected_err, res.stderr)
        self.assertEqual(before_rows, self.r.bd('export', '--all').stdout)
        self.assertEqual(before_receipts, receipt_files())

        # SSH/non-web endpoint write remains 403 (no new SSH/web/cross-project grant).
        ssh_refused = native_fixture.endpoint.execute(
            self.root, {'project': 'pp', 'actor': 'ops', 'action': 'interface', 'args': ['revise', '@attachment:p'],
                        'attachments': {'p': {'flag': '--file', 'text': json.dumps(v2_body)}}},
            key_projects=frozenset({'pp'}))
        self.assertEqual(403, ssh_refused['records_status'])
        self.assertEqual(before_rows, self.r.bd('export', '--all').stdout)

        # 4. Host operator writes rev 2 as a DRAFT attributed 'written by host operator ops on behalf of area area'.
        r2 = run_apply(v2_body, actor='ops', name='v2.json')
        self.assertEqual(0, r2.returncode, r2.stderr)
        v2_out = json.loads(r2.stdout)
        expected_attr = 'written by host operator ops on behalf of area area'
        self.assertEqual((2, 'draft', 'draft', expected_attr),
                         (v2_out['revision'], v2_out['state'], v2_out['lifecycle'], v2_out['attribution']))

        # Native history comment + HTTP register both show attribution, while active accepted rev 1 stays visible.
        anchor = next(r for r in pp_rows() if r['id'] == v1_out['native_id'])
        rev2_comments = [c for c in anchor.get('comments') or []
                         if (ir.parse_entry(c.get('text')) or {}).get('revision') == 2]
        self.assertEqual(1, len(rev2_comments))
        self.assertEqual('ops', rev2_comments[0]['author'])
        self.assertIn(expected_attr, rev2_comments[0]['text'])

        http_get = h.request('GET', '/v1/projects/pp/interfaces/iface.hostops.v1', token=self.owner)
        self.assertEqual(200, http_get.status, http_get.data)
        self.assertEqual(1, http_get.data['record']['revision'])
        self.assertEqual(2, http_get.data['proposed']['revision'])
        self.assertEqual('ops', http_get.data['proposed_by'])
        self.assertEqual(expected_attr, http_get.data['proposed']['attribution'])
        self.assertEqual(expected_attr, http_get.data['proposed_attribution'])
        self.assertTrue(http_get.data['program_coverage']['complete'])
        http_list = h.request('GET', '/v1/projects/pp/interfaces', token=self.owner)
        self.assertEqual(200, http_list.status, http_list.data)
        listed = next(item for item in http_list.data['items'] if item['key'] == 'iface.hostops.v1')
        self.assertEqual(expected_attr, listed['proposed']['attribution'])
        self.assertEqual(expected_attr, listed['proposed_attribution'])

        # Draft rev 2 does not satisfy an accepted-provider pin; rev 1 still does.
        ctx_check = ir.ProgramContext('pp', lambda p: pp_rows() if p == 'pp' else [], operators=['ops', 'ops2'])
        self.assertTrue(ctx_check.accepted_pin('iface.hostops.v1', 1))
        self.assertFalse(ctx_check.accepted_pin('iface.hostops.v1', 2))

        # Exact retry of rev 2 reconciles with zero new native comments/writes.
        after_r2_rows = self.r.bd('export', '--all').stdout
        r2_retry = run_apply(v2_body, actor='ops', name='v2.json')
        self.assertEqual(0, r2_retry.returncode, r2_retry.stderr)
        self.assertTrue(json.loads(r2_retry.stdout)['reconciled'])
        self.assertEqual(after_r2_rows, self.r.bd('export', '--all').stdout)

        # 5. Condition 3a: removing 'ops' from the allowlist causes acceptance of rev 2 to be refused!
        self.deployment(operators=['ops2'], coordinator_writes=True, independent_approval=False)
        decision2 = json.loads(self.r.bd('create', 'Host accept rev 2 decision', '--type', 'decision', '--json').stdout)['id']
        accept2_body = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'pscp-accept-v2',
                        'key': 'iface.hostops.v1', 'revision': 2, 'record_sha256': v2_out['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(decision_id=decision2)}
        before_refused_accept = self.r.bd('export', '--all').stdout
        refused_removed = run_apply(accept2_body, actor='ops2', name='accept2.json')
        self.assertNotEqual(0, refused_removed.returncode)
        self.assertIn('proposer no longer coordinates', refused_removed.stderr)
        self.assertEqual(before_refused_accept, self.r.bd('export', '--all').stdout)

        # Restore 'ops' to allowlist -> separate F3 acceptance by ops2 succeeds (rev 3) and preserves attribution.
        self.deployment(operators=['ops', 'ops2'], coordinator_writes=True, independent_approval=False)
        acc2 = run_apply(accept2_body, actor='ops2', name='accept2.json')
        self.assertEqual(0, acc2.returncode, acc2.stderr)
        acc2_out = json.loads(acc2.stdout)
        self.assertEqual((3, 'accepted', expected_attr),
                         (acc2_out['revision'], acc2_out['lifecycle'], acc2_out['attribution']))
        http_after = h.request('GET', '/v1/projects/pp/interfaces/iface.hostops.v1', token=self.owner)
        self.assertEqual(3, http_after.data['record']['revision'])
        self.assertIsNone(http_after.data['proposed'])
        self.assertEqual(expected_attr, http_after.data['record']['attribution'])
        self.assertEqual(expected_attr, http_after.data['attribution'])
        self.assertTrue(http_after.data['program_coverage']['complete'])
        # Exact retry of accept is idempotent.
        after_acc2_rows = self.r.bd('export', '--all').stdout
        acc2_retry = run_apply(accept2_body, actor='ops2', name='accept2.json')
        self.assertEqual(0, acc2_retry.returncode, acc2_retry.stderr)
        self.assertEqual(after_acc2_rows, self.r.bd('export', '--all').stdout)

        # 6. Condition 3b: listed HTTP-shaped operator whose stored proposer check fails for 'area'.
        uid = h.create_account(self.owner, 'listed-http-op', 'listed-password-1')
        for project in ('pp', 'area'):
            self.assertEqual(200, h.request('PUT', '/v1/projects/' + project + '/members/' + uid,
                                            {'role': 'coordinator'}, token=self.owner).status)
        uid_token = h.login('listed-http-op', 'listed-password-1')[0]
        self.deployment(operators=['ops', 'ops2', uid], coordinator_writes=True, independent_approval=False)
        v4_body = payload(operation='revise', operation_id='pscp-httpop-v4', key='iface.hostops.v1',
                          revision=4, expected_sha256=acc2_out['sha256'], owner_project='area',
                          compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                          meaning='Draft by listed HTTP-shaped operator')
        # Host CLI itself never acts under an HTTP-shaped actor (kittrial-5bb.454 trust boundary).
        r4_cli = run_apply(v4_body, actor=uid, name='v4.json')
        self.assertNotEqual(0, r4_cli.returncode)
        self.assertIn('HTTP account or agent id', r4_cli.stderr)
        # uid (still listed in deployment.private.json operators) proposes rev 4 via HTTP while coordinating 'area'.
        http_v4 = dict(v4_body)
        for k in ('operation', 'operation_id', 'schema_version'):
            http_v4.pop(k, None)
        r4 = h.request('POST', '/v1/projects/pp/interfaces/iface.hostops.v1/revisions',
                       http_v4, token=uid_token, key='pscp-httpop-v4')
        self.assertEqual(200, r4.status, r4.data)
        v4_out = r4.data
        # Demote uid in 'area' while KEEPING uid on deployment.private.json operators -> acceptance MUST refuse.
        self.assertEqual(200, h.request('PUT', '/v1/projects/area/members/' + uid,
                                        {'role': 'contributor'}, token=self.owner).status)
        decision4 = json.loads(self.r.bd('create', 'Host accept rev 4 decision', '--type', 'decision', '--json').stdout)['id']
        accept4_body = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'pscp-accept-v4',
                        'key': 'iface.hostops.v1', 'revision': 4, 'record_sha256': v4_out['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(decision_id=decision4)}
        before_demoted = self.r.bd('export', '--all').stdout
        refused_listed = run_apply(accept4_body, actor='ops', name='accept4.json')
        self.assertNotEqual(0, refused_listed.returncode)
        self.assertIn('proposer no longer coordinates', refused_listed.stderr)
        self.assertEqual(before_demoted, self.r.bd('export', '--all').stdout)
        # Restore uid's coordinator role in 'area' -> acceptance succeeds (rev 5).
        self.assertEqual(200, h.request('PUT', '/v1/projects/area/members/' + uid,
                                        {'role': 'coordinator'}, token=self.owner).status)
        acc4 = run_apply(accept4_body, actor='ops', name='accept4.json')
        self.assertEqual(0, acc4.returncode, acc4.stderr)
        acc4_out = json.loads(acc4.stdout)
        self.assertEqual(5, acc4_out['revision'])

        # 7. Concurrent second host revise targeting rev 6 with different content serializes cleanly under lock.
        race_a = payload(operation='revise', operation_id='pscp-race-a', key='iface.hostops.v1',
                         revision=6, expected_sha256=acc4_out['sha256'], owner_project='area',
                         compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                         meaning='Concurrent proposal A')
        race_b = payload(operation='revise', operation_id='pscp-race-b', key='iface.hostops.v1',
                         revision=6, expected_sha256=acc4_out['sha256'], owner_project='area',
                         compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                         meaning='Concurrent proposal B')
        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            fa = pool.submit(run_apply, race_a, 'ops', True, 'race-a.json', 30)
            fb = pool.submit(run_apply, race_b, 'ops2', True, 'race-b.json', 30)
            res_a, res_b = fa.result(timeout=35), fb.result(timeout=35)
        self.assertLess(time.monotonic() - t0, 30)
        codes = sorted([res_a.returncode, res_b.returncode])
        self.assertEqual([0, 1], codes, (res_a.returncode, res_a.stderr, res_b.returncode, res_b.stderr))
        loser = res_a if res_a.returncode != 0 else res_b
        self.assertIn('already exists with different content', loser.stderr)
        anchor_after = next(r for r in pp_rows() if r['id'] == v1_out['native_id'])
        rev6_comments = [c for c in anchor_after.get('comments') or []
                         if (ir.parse_entry(c.get('text')) or {}).get('revision') == 6]
        self.assertEqual(1, len(rev6_comments))
        self.assertEqual(1, sum(1 for r in pp_rows() if 'interface-key:iface-hostops-v1' in (r.get('labels') or [])))

        # 8. kittrial-pscp r2/r3: program view surfaces pending_draft, attribution, and verification over real HTTP.
        prog_pending = h.request('GET', '/v1/projects/pp/program', token=self.owner)
        self.assertEqual(200, prog_pending.status, prog_pending.data)
        prog_item = next(i for i in prog_pending.data['interfaces']['items'] if i['key'] == 'iface.hostops.v1')
        self.assertIsNotNone(prog_item.get('pending_draft'))
        self.assertEqual(6, prog_item['pending_draft'].get('revision'))
        self.assertIn('written by host operator ', prog_item['pending_draft'].get('attribution') or '')
        self.assertTrue(prog_item['pending_draft'].get('attribution_verified'))

        # 9. kittrial-pscp r2 (duplicate-json-keys MUST): top-level and nested duplicate JSON keys refused
        # for draft, revise, and accept with zero native or receipt changes.
        before_dup_rows = self.r.bd('export', '--all').stdout
        before_dup_receipts = receipt_files()
        raw_draft_dup = json.dumps(v1_body)[:-1] + ', "operation": "draft"}'
        raw_revise_top_dup = json.dumps(race_a)[:-1] + ', "meaning": "shadow"}'
        raw_revise_nested_dup = json.dumps(race_a).replace(
            '"rule": "additive-within-major"',
            '"rule": "additive-within-major", "rule": "additive-within-major"')
        raw_accept_nested_dup = json.dumps(accept2_body).replace(
            '"decision_id": "%s"' % decision2,
            '"decision_id": "%s", "decision_id": "%s"' % (decision2, decision2))
        for label, raw_json in [
            ('draft-top-dup', raw_draft_dup),
            ('revise-top-dup', raw_revise_top_dup),
            ('revise-nested-dup', raw_revise_nested_dup),
            ('accept-nested-dup', raw_accept_nested_dup),
        ]:
            with self.subTest(dup=label):
                fpath = self.root / ('dup-%s.json' % label)
                fpath.write_text(raw_json, encoding='utf-8')
                res = subprocess.run(
                    [sys.executable, admin_py, '--root', str(self.root),
                     'interface-apply', 'pp', '--actor', 'ops', '--file', str(fpath), '--state', state_file],
                    env=native_fixture.admin.environment(self.root), capture_output=True, text=True, timeout=30)
                self.assertNotEqual(0, res.returncode, res.stdout)
                self.assertIn('duplicate JSON key', res.stderr)
        self.assertEqual(before_dup_rows, self.r.bd('export', '--all').stdout)
        self.assertEqual(before_dup_receipts, receipt_files())

        # 10. kittrial-pscp r2 (fresh-id-replay MUST): 2-caller and 3-caller same-content races with
        # distinct operation_ids produce exactly 1 exit 0, 1 comment, and 1 receipt; fresh-id stale-hash refuses.
        rev6_rec = ir.get(pp_rows(), 'iface.hostops.v1', ['ops', 'ops2'])['proposed']
        before_2r_receipts = receipt_files()
        same_2a = payload(operation='revise', operation_id='pscp-same2-a', key='iface.hostops.v1',
                          revision=7, expected_sha256=rev6_rec['sha256'], owner_project='area',
                          compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                          meaning='Same content 2-caller race')
        same_2b = dict(same_2a, operation_id='pscp-same2-b')
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            fa = pool.submit(run_apply, same_2a, 'ops', True, 'same2-a.json', 30)
            fb = pool.submit(run_apply, same_2b, 'ops', True, 'same2-b.json', 30)
            res2a, res2b = fa.result(timeout=35), fb.result(timeout=35)
        self.assertEqual([0, 1], sorted([res2a.returncode, res2b.returncode]),
                         (res2a.returncode, res2a.stderr, res2b.returncode, res2b.stderr))
        loser2 = res2a if res2a.returncode != 0 else res2b
        self.assertIn('Revision 7 of iface.hostops.v1 already exists', loser2.stderr)
        self.assertEqual(len(before_2r_receipts) + 1, len(receipt_files()))
        rev7_comments = [c for c in next(r for r in pp_rows() if r['id'] == v1_out['native_id']).get('comments') or []
                         if (ir.parse_entry(c.get('text')) or {}).get('revision') == 7]
        self.assertEqual(1, len(rev7_comments))

        rev7_rec = ir.get(pp_rows(), 'iface.hostops.v1', ['ops', 'ops2'])['proposed']
        before_3r_receipts = receipt_files()
        same_3 = [payload(operation='revise', operation_id='pscp-same3-%d' % i, key='iface.hostops.v1',
                          revision=8, expected_sha256=rev7_rec['sha256'], owner_project='area',
                          compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                          meaning='Same content 3-caller race') for i in range(3)]
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            futs = [pool.submit(run_apply, body, 'ops', True, 'same3-%d.json' % i, 30) for i, body in enumerate(same_3)]
            res3 = [f.result(timeout=35) for f in futs]
        self.assertEqual([0, 1, 1], sorted(r.returncode for r in res3),
                         [(r.returncode, r.stderr) for r in res3])
        self.assertEqual(len(before_3r_receipts) + 1, len(receipt_files()))
        rev8_comments = [c for c in next(r for r in pp_rows() if r['id'] == v1_out['native_id']).get('comments') or []
                         if (ir.parse_entry(c.get('text')) or {}).get('revision') == 8]
        self.assertEqual(1, len(rev8_comments))
        # Fresh-id stale-hash replay targeting already-written rev 8 refuses with zero new receipts.
        after_3r_receipts = receipt_files()
        stale_fresh = dict(same_3[0], operation_id='pscp-same3-stale', expected_sha256='0' * 64)
        stale_res = run_apply(stale_fresh, actor='ops', name='same3-stale.json')
        self.assertNotEqual(0, stale_res.returncode)
        self.assertIn('Revision 8 of iface.hostops.v1 already exists', stale_res.stderr)
        self.assertEqual(after_3r_receipts, receipt_files())

        # 11. kittrial-pscp r2 (kills Opus O1): unlisted actor with missing payload, missing --state, or
        # non-JSON payload is refused as non-operator BEFORE opening/parsing the payload file.
        non_json = self.root / 'not-json.txt'
        non_json.write_text('{not valid json', encoding='utf-8')
        for label, extra in [
            ('missing-payload', ['--file', str(self.root / 'missing-payload.json')]),
            ('missing-payload-and-state', ['--file', str(self.root / 'missing-payload.json'),
                                           '--state', str(self.root / 'missing-state.json')]),
            ('non-json-payload', ['--file', str(non_json)]),
        ]:
            with self.subTest(o1=label):
                res = subprocess.run(
                    [sys.executable, admin_py, '--root', str(self.root),
                     'interface-apply', 'pp', '--actor', 'outsider', *extra],
                    env=native_fixture.admin.environment(self.root), capture_output=True, text=True, timeout=30)
                self.assertNotEqual(0, res.returncode, res.stdout)
                self.assertIn('configured operator', res.stderr)

        # 12. kittrial-pscp r2/r3 (kills Opus O2 + codexrev SHOULD 1): explicit synchronization on the
        # final exclusive lock acquisition at admin.py:12250 (http_authority.file_lock uses non-blocking
        # LOCK_EX|LOCK_NB retry, so /proc/locks never sees a kernel-blocked waiter). Wrap
        # http_authority.file_lock in the child so ONLY the final exclusive (shared=False) acquisition
        # of pp/.coordination.lock signals a pipe BEFORE entering the real file_lock; hold LOCK_SH in
        # the parent so prepare()'s shared lock succeeds while the final exclusive lock genuinely blocks,
        # then remove 'ops' from deployment.private.json and release LOCK_SH.
        import fcntl
        rev8_rec = ir.get(pp_rows(), 'iface.hostops.v1', ['ops', 'ops2'])['proposed']
        o2_body = payload(operation='revise', operation_id='pscp-o2-rev9', key='iface.hostops.v1',
                          revision=9, expected_sha256=rev8_rec['sha256'], owner_project='area',
                          compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                          meaning='Must be refused after in-lock operator removal')
        o2_file = self.root / 'o2-rev9.json'
        o2_file.write_text(json.dumps(o2_body), encoding='utf-8')
        before_o2_rows = self.r.bd('export', '--all').stdout
        before_o2_receipts = {p.name: p.read_bytes() for p in (self.root / 'projects' / 'pp' / '.interface-requests').glob('*.json')}
        lock_path = self.root / 'projects' / 'pp' / '.coordination.lock'
        lock_path.touch(exist_ok=True)
        signal_file = self.root / 'o2-entering-final-lock.flag'
        if signal_file.exists():
            signal_file.unlink()
        wrapper_code = (
            'import contextlib, os, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, %r)\n'
            'import http_authority, admin\n'
            'real_lock = http_authority.file_lock\n'
            'target = os.path.abspath(%r)\n'
            'sig = Path(%r)\n'
            '@contextlib.contextmanager\n'
            'def signaled_lock(path, timeout=60.0, poll=0.02, shared=False):\n'
            '    if not shared and os.path.abspath(str(path)) == target:\n'
            '        tmp = sig.with_suffix(".tmp")\n'
            '        tmp.write_text(str(os.getpid()), encoding="utf-8")\n'
            '        tmp.replace(sig)\n'
            '    with real_lock(path, timeout=timeout, poll=poll, shared=shared):\n'
            '        yield\n'
            'http_authority.file_lock = signaled_lock\n'
            'sys.argv = %r\n'
            'admin.run_main()\n'
        ) % (
            str(Path(admin_py).resolve().parent),
            str(lock_path),
            str(signal_file),
            [admin_py, '--root', str(self.root), 'interface-apply', 'pp',
             '--actor', 'ops', '--file', str(o2_file), '--state', state_file],
        )

        with lock_path.open('a') as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_SH)
            proc = subprocess.Popen(
                [sys.executable, '-c', wrapper_code],
                env=native_fixture.admin.environment(self.root),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 60.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None or signal_file.is_file():
                        break
                    time.sleep(0.02)
                self.assertTrue(signal_file.is_file(), 'admin.py did not signal entry to final exclusive .coordination.lock')
                self.assertEqual(str(proc.pid), signal_file.read_text(encoding='utf-8').strip())
                # Confirm the real exclusive lock is genuinely blocked while LOCK_SH is held.
                time.sleep(0.15)
                self.assertIsNone(proc.poll(), 'admin.py did not block on final exclusive .coordination.lock while LOCK_SH was held')
                self.deployment(operators=['ops2'], coordinator_writes=True, independent_approval=False)
            finally:
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            out_o2, err_o2 = proc.communicate(timeout=60)
        self.deployment(operators=['ops', 'ops2'], coordinator_writes=True, independent_approval=False)
        self.assertNotEqual(0, proc.returncode, out_o2)
        self.assertIn('configured operator', err_o2)
        self.assertEqual(before_o2_rows, self.r.bd('export', '--all').stdout)
        after_o2_receipts = {p.name: p.read_bytes() for p in (self.root / 'projects' / 'pp' / '.interface-requests').glob('*.json')}
        self.assertEqual(before_o2_receipts, after_o2_receipts)



@unittest.skipIf(native_fixture.endpoint is None,'native endpoint is POSIX-only')
@unittest.skipIf(native_fixture.BD is None,'requires pinned ORCHESTRA_BD_BIN')
class Fable488NativeInterfaceFindingsTests(fixture.NativeLinkTests):
    """kittrial-5bb.488: real-bd + HTTP + canonical endpoint pins for F1 (incl. C3), F2 (incl. C4), F4."""
    test_native_a_program_link_from_proposal_to_the_read=None

    def _init_linked_area(self, area_name='area'):
        area = self.root / 'projects' / area_name
        area.mkdir()
        init = subprocess.run(
            [str(self.r.bd_path), 'init', '--server', '--external', '--server-host', '127.0.0.1',
             '--server-port', str(self.runtime.port), '--server-user', 'root', '--prefix', area_name,
             '--database', area_name, '--skip-agents', '--skip-hooks', '--non-interactive'],
            cwd=area, env=native_fixture.admin.environment(self.root),
            capture_output=True, text=True, timeout=90)
        self.assertEqual(0, init.returncode, init.stderr)
        made = self.harness.request('POST', '/v1/projects', {'project_id': area_name, 'name': 'Synthetic ' + area_name},
                                    token=self.owner)
        self.assertEqual(201, made.status, made.data)
        for project, key, text in [('pp', 'program.area.' + area_name, 'Area: %s\nState: in' % area_name),
                                   (area_name, 'program.member-of', 'Program: pp\nState: in')]:
            run = lambda args, project=project: native_fixture.admin.run_bd(self.root, project, ['--actor', 'ops', *args])
            decision = json.loads(run(['create', 'Join program', '--type', 'decision', '--json']))['id']
            body = {'schema_version': 1, 'operation': 'draft', 'operation_id': 'f488-link-%s-%s' % (project, key),
                    'key': key, 'title': 'Synthetic link', 'statement': text,
                    'authority': {'type': 'decision', 'id': decision}, 'owner': 'person:maintainer',
                    'review_by': (datetime.date.today() + datetime.timedelta(days=90)).isoformat(),
                    'tags': [], 'decisions': [], 'acceptance_state': 'accepted',
                    'acceptance': acceptance(decision_id=decision)}
            refs.apply_native(body, 'ops', run, self.root / 'projects' / project, operator=True, operators=['ops'])

    def _update_link_state(self, project, key, text, op_prefix):
        run = lambda args: native_fixture.admin.run_bd(self.root, project, ['--actor', 'ops', *args])
        rows = refs.KIND.read_key_rows(run, key)
        cur = refs.get(rows, key, ['ops'])['record']
        decision = json.loads(run(['create', 'Update link', '--type', 'decision', '--json']))['id']
        rev_body = {'schema_version': 1, 'operation': 'revise', 'operation_id': op_prefix + '-rev',
                    'key': key, 'revision': cur['revision'] + 1, 'expected_sha256': cur['sha256'],
                    'title': 'Synthetic link', 'statement': text,
                    'authority': {'type': 'decision', 'id': decision}, 'owner': 'person:maintainer',
                    'review_by': (datetime.date.today() + datetime.timedelta(days=90)).isoformat(),
                    'tags': [], 'decisions': []}
        refs.apply_native(rev_body, 'ops', run, self.root / 'projects' / project, operator=False, operators=['ops'])
        rows2 = refs.KIND.read_key_rows(run, key)
        draft = refs.get(rows2, key, ['ops'])['proposed']
        acc_body = {'schema_version': 1, 'operation': 'accept', 'operation_id': op_prefix + '-acc',
                    'key': key, 'revision': draft['revision'], 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(decision_id=decision)}
        refs.apply_native(acc_body, 'ops', run, self.root / 'projects' / project, operator=True, operators=['ops'])

    def test_native_f1_area_left_blocks_retirement_and_c3_unauthorized_read_isolation(self):
        import program_isolation
        self.deployment(operators=['ops'], coordinator_writes=True, independent_approval=False)
        h = self.harness
        self._init_linked_area('area1')
        self._init_linked_area('dep1')
        body = payload(key='iface.f1.v1', owner_project='area1')
        for k in ('operation', 'operation_id', 'schema_version', 'revision', 'expected_sha256'):
            body.pop(k, None)
        proposed = h.request('POST', '/v1/projects/pp/interfaces', body, token=self.owner, key='f488-n-iface')
        self.assertEqual(201, proposed.status, proposed.data)
        acc = h.request('POST', '/v1/projects/pp/interfaces/iface.f1.v1/accept',
                        {'expected_revision': 1, 'record_sha256': proposed.data['sha256'], 'evidence': 'ok'},
                        token=self.owner, key='f488-n-iface-acc')
        self.assertEqual(200, acc.status, acc.data)
        rec = h.request('GET', '/v1/projects/pp/interfaces/iface.f1.v1', token=self.owner).data['record']
        # Accepted consumer in 'dep1'.
        cap = _valid_cap_propose('synthetic.dep.consumer')
        cap['interfaces'] = [{'iface': 'iface:pp/iface.f1.v1@2', 'role': 'consumes'}]
        c_made = h.request('POST', '/v1/projects/dep1/capabilities', cap, token=self.owner, key='f488-n-cap')
        self.assertEqual(201, c_made.status, c_made.data)
        c_acc = h.request('POST', '/v1/projects/dep1/capabilities/synthetic.dep.consumer/accept',
                          {'expected_revision': 1, 'record_sha256': c_made.data['sha256'],
                           'evidence': 'ok', 'unverified_pointer_reason': 'Synthetic test'},
                          token=self.owner, key='f488-n-cap-acc')
        self.assertEqual(200, c_acc.status, c_acc.data)
        # Unilateral State: left on 'dep1' while pp still says State: in.
        self._update_link_state('dep1', 'program.member-of', 'Program: pp\nState: left', 'f488-dep-leave')
        # Propose state-only retirement and attempt accept -> 409 blocked by consumer, zero native delta.
        ret_draft = h.request('POST', '/v1/projects/pp/interfaces/iface.f1.v1/revisions',
                              dict(body, revision=3, expected_sha256=rec['sha256'], state='retired'),
                              token=self.owner, key='f488-n-ret-draft')
        self.assertEqual(200, ret_draft.status, ret_draft.data)
        before = self.r.bd('export', '--all').stdout
        refused = h.request('POST', '/v1/projects/pp/interfaces/iface.f1.v1/accept',
                            {'expected_revision': 3, 'record_sha256': ret_draft.data['sha256'], 'evidence': 'retire'},
                            token=self.owner, key='f488-n-ret-refused')
        self.assertEqual(409, refused.status, refused.data)
        self.assertIn('1 known current consumers', refused.data['error']['message'])
        self.assertEqual(before, self.r.bd('export', '--all').stdout)
        # C3: A program coordinator who CANNOT read 'dep1' never receives departed area records or consumer counts.
        uid = h.create_account(self.owner, 'limited-pp-coord', 'limited-password-1')
        self.assertEqual(200, h.request('PUT', '/v1/projects/pp/members/' + uid, {'role': 'coordinator'}, token=self.owner).status)
        self.assertEqual(200, h.request('PUT', '/v1/projects/area1/members/' + uid, {'role': 'viewer'}, token=self.owner).status)
        limited_tok = h.login('limited-pp-coord', 'limited-password-1')[0]
        lim_ifaces = h.request('GET', '/v1/projects/pp/interfaces', token=limited_tok)
        self.assertEqual(200, lim_ifaces.status, lim_ifaces.data)
        self.assertFalse(lim_ifaces.data['program_coverage']['complete'])
        self.assertGreaterEqual(lim_ifaces.data['program_coverage']['unavailable_areas'], 1)
        lim_prog = h.request('GET', '/v1/projects/pp/program', token=limited_tok)
        self.assertEqual(200, lim_prog.status, lim_prog.data)
        program_isolation.assert_interfaces_section_hidden(self, lim_prog.data['interfaces'], {'dep1'})
        lim_ret = h.request('POST', '/v1/projects/pp/interfaces/iface.f1.v1/accept',
                            {'expected_revision': 3, 'record_sha256': ret_draft.data['sha256'], 'evidence': 'retire'},
                            token=limited_tok, key='f488-n-ret-limited')
        self.assertEqual(409, lim_ret.status, lim_ret.data)
        self.assertIn('incomplete coverage', lim_ret.data['error']['message'])
        self.assertIn('0 known current consumers', lim_ret.data['error']['message'])
        self.assertEqual(before, self.r.bd('export', '--all').stdout)
        # Program-side withdrawal cutoff -> retirement succeeds.
        self._update_link_state('pp', 'program.area.dep1', 'Area: dep1\nState: left', 'f488-pp-withdraw')
        ok_ret = h.request('POST', '/v1/projects/pp/interfaces/iface.f1.v1/accept',
                           {'expected_revision': 3, 'record_sha256': ret_draft.data['sha256'], 'evidence': 'retire'},
                           token=self.owner, key='f488-n-ret-ok')
        self.assertEqual(200, ok_ret.status, ok_ret.data)
        self.assertEqual('retired', ok_ret.data['lifecycle'])

    def test_native_f2_unqualified_token_warns_host_and_http_byte_equal_apart_from_warning(self):
        self.deployment(operators=['ops'], coordinator_writes=True, independent_approval=False)
        h = self.harness
        self._init_linked_area('area2')
        for key, token_str in [('synthetic.unqual', 'iface:iface.quotes.v1@2'),
                               ('synthetic.qual', 'iface:pp/iface.quotes.v1@2')]:
            cap = _valid_cap_propose(key)
            cap['interfaces'] = [{'iface': token_str, 'role': 'consumes'}]
            made = h.request('POST', '/v1/projects/area2/capabilities', cap, token=self.owner, key='f488-cap-' + key)
            self.assertEqual(201, made.status, made.data)
            acc = h.request('POST', '/v1/projects/area2/capabilities/%s/accept' % key,
                            {'expected_revision': 1, 'record_sha256': made.data['sha256'],
                             'evidence': 'ok', 'unverified_pointer_reason': 'Synthetic test'},
                            token=self.owner, key='f488-cap-acc-' + key)
            self.assertEqual(200, acc.status, acc.data)
        # Compare host (canonical endpoint.py) vs HTTP (GET /v1/projects/area2/capabilities/{key}).
        host_u_rep = native_fixture.endpoint.execute(
            self.root, {'project': 'area2', 'actor': 'ops', 'action': 'capability', 'args': ['get', 'synthetic.unqual']})
        self.assertEqual(0, host_u_rep['returncode'], host_u_rep)
        host_u = json.loads(host_u_rep['stdout'])
        http_u_rep = h.request('GET', '/v1/projects/area2/capabilities/synthetic.unqual', token=self.owner)
        self.assertEqual(200, http_u_rep.status, http_u_rep.data)
        http_u = http_u_rep.data
        expected_w = [{'code': 'unqualified-interface-token',
                       'detail': 'Unqualified interface token iface:iface.quotes.v1@2 resolves in project area2; '
                                 'use iface:<program>/iface.quotes.v1@2 to target another program'}]
        self.assertEqual(expected_w, host_u['warnings'])
        self.assertEqual(
            json.dumps(host_u['warnings'], sort_keys=True).encode('utf-8'),
            json.dumps(http_u['warnings'], sort_keys=True).encode('utf-8'))
        # Core host fields (stripping HTTP _enrich_record_view display-name keys on acceptance) are byte-equal.
        http_u_core = {k: copy.deepcopy(http_u[k]) for k in host_u}
        if isinstance(http_u_core.get('acceptance'), dict):
            http_u_core['acceptance'].pop('operator_name', None)
            http_u_core['acceptance'].pop('proposer_name', None)
        self.assertEqual(
            json.dumps(host_u, sort_keys=True).encode('utf-8'),
            json.dumps(http_u_core, sort_keys=True).encode('utf-8'))
        # Qualified token emits zero unqualified-interface-token warnings on both host and HTTP.
        host_q_rep = native_fixture.endpoint.execute(
            self.root, {'project': 'area2', 'actor': 'ops', 'action': 'capability', 'args': ['get', 'synthetic.qual']})
        self.assertEqual(0, host_q_rep['returncode'], host_q_rep)
        host_q = json.loads(host_q_rep['stdout'])
        http_q = h.request('GET', '/v1/projects/area2/capabilities/synthetic.qual', token=self.owner).data
        self.assertEqual([], host_q['warnings'])
        self.assertEqual([], http_q['warnings'])

    def test_native_f4_accepted_successor_refuses_revival_over_http(self):
        self.deployment(operators=['ops'], coordinator_writes=True, independent_approval=False)
        h = self.harness
        self._init_linked_area('area4')
        body = payload(key='iface.f4.v1', owner_project='area4')
        for k in ('operation', 'operation_id', 'schema_version', 'revision', 'expected_sha256'):
            body.pop(k, None)
        p1 = h.request('POST', '/v1/projects/pp/interfaces', body, token=self.owner, key='f488-s9-p1')
        self.assertEqual(201, p1.status, p1.data)
        self.assertEqual(200, h.request('POST', '/v1/projects/pp/interfaces/iface.f4.v1/accept',
                                        {'expected_revision': 1, 'record_sha256': p1.data['sha256'], 'evidence': 'ok'},
                                        token=self.owner, key='f488-s9-a1').status)
        body2 = dict(body, key='iface.f4.v2', name='Quotes v2', replaces='iface.f4.v1')
        p2 = h.request('POST', '/v1/projects/pp/interfaces', body2, token=self.owner, key='f488-s9-p2')
        self.assertEqual(201, p2.status, p2.data)
        a2 = h.request('POST', '/v1/projects/pp/interfaces/iface.f4.v2/accept',
                       {'expected_revision': 1, 'record_sha256': p2.data['sha256'], 'evidence': 'ok'},
                       token=self.owner, key='f488-s9-a2')
        self.assertEqual(200, a2.status, a2.data)
        dep_v1 = h.request('GET', '/v1/projects/pp/interfaces/iface.f4.v1', token=self.owner).data['record']
        self.assertEqual('deprecated', dep_v1['state'])
        revive = h.request('POST', '/v1/projects/pp/interfaces/iface.f4.v1/revisions',
                           dict(body, revision=dep_v1['revision'] + 1, expected_sha256=dep_v1['sha256'],
                                compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                                meaning='HTTP revival attempt', state='accepted'),
                           token=self.owner, key='f488-s9-revive-draft')
        self.assertEqual(200, revive.status, revive.data)
        before = self.r.bd('export', '--all').stdout
        refused = h.request('POST', '/v1/projects/pp/interfaces/iface.f4.v1/accept',
                            {'expected_revision': dep_v1['revision'] + 1, 'record_sha256': revive.data['sha256'],
                             'evidence': 'revive'},
                            token=self.owner, key='f488-s9-revive-acc')
        self.assertEqual(409, refused.status, refused.data)
        self.assertIn('iface.f4.v2', refused.data['error']['message'])
        self.assertEqual(before, self.r.bd('export', '--all').stdout)
        self.assertEqual('deprecated', h.request('GET', '/v1/projects/pp/interfaces/iface.f4.v1', token=self.owner).data['lifecycle'])


@unittest.skipIf(native_fixture.endpoint is None,'native endpoint is POSIX-only')
@unittest.skipIf(native_fixture.BD is None,'requires pinned ORCHESTRA_BD_BIN')
class Fable488NativeR2Tests(Fable488NativeInterfaceFindingsTests):
    """kittrial-5bb.488 r2: isolated real-bd + HTTP pins for must-1 (F3 422 untruncated) and F4 Q1/Q2."""
    test_native_f1_area_left_blocks_retirement_and_c3_unauthorized_read_isolation = None
    test_native_f2_unqualified_token_warns_host_and_http_byte_equal_apart_from_warning = None
    test_native_f4_accepted_successor_refuses_revival_over_http = None

    def test_native_f3_overdue_retirement_refusal_arrives_untruncated_over_http(self):
        from unittest.mock import patch
        import interface_records as ir
        self.deployment(operators=['ops'], coordinator_writes=True, independent_approval=False)
        h = self.harness
        self._init_linked_area('area3')
        try:
            # Seed a genuine accepted interface in real bd whose review_by has already elapsed.
            past_today = datetime.date.today() - datetime.timedelta(days=45)
            overdue_review = (datetime.date.today() - datetime.timedelta(days=15)).isoformat()
            run_pp = lambda args: native_fixture.admin.run_bd(self.root, 'pp', ['--actor', 'ops', *args])
            decision = json.loads(run_pp(['create', 'Seed overdue interface', '--type', 'decision', '--json']))['id']
            def read_project(name):
                p = self.root / 'projects' / name
                if not p.is_dir():
                    return None
                out = native_fixture.admin.run_bd(self.root, name, ['--actor', 'ops', 'export', '--all'])
                return [json.loads(line) for line in out.splitlines() if line.strip()]
            ctx = ir.ProgramContext('pp', read_project, operators=['ops'])
            with patch.object(ir.time, 'gmtime', return_value=past_today.timetuple()), ir.context(ctx):
                ir.apply_native(
                    payload(operation='draft', operation_id='f488-f3-seed', key='iface.f3.v1',
                            owner_project='area3', review_by=overdue_review,
                            acceptance_state='accepted', acceptance=acceptance(decision_id=decision)),
                    'ops', run_pp, self.root / 'projects' / 'pp', operator=True, operators=['ops'])
            rec = h.request('GET', '/v1/projects/pp/interfaces/iface.f3.v1', token=self.owner).data['record']
            self.assertEqual(overdue_review, rec['review_by'])
            # Attempt state-only retirement over real HTTP (real endpoint subprocess + real 200-char DETAIL_LIMIT).
            body = payload(key='iface.f3.v1', owner_project='area3', review_by=overdue_review)
            for k in ('operation', 'operation_id', 'schema_version', 'revision', 'expected_sha256'):
                body.pop(k, None)
            before = self.r.bd('export', '--all').stdout
            refused = h.request(
                'POST', '/v1/projects/pp/interfaces/iface.f3.v1/revisions',
                dict(body, revision=rec['revision'] + 1, expected_sha256=rec['sha256'], state='retired'),
                token=self.owner, key='f488-f3-http-retire')
            self.assertEqual(422, refused.status, refused.data)
            msg = refused.data['error']['message']
            self.assertIn('an additive revision that keeps the current state and refreshes review_by', msg)
            self.assertTrue(msg.endswith('then a state-only retirement'),
                            'F3 guidance truncated or incomplete over HTTP: %r' % (msg,))
            self.assertEqual(before, self.r.bd('export', '--all').stdout)
        finally:
            self._update_link_state('pp', 'program.area.area3', 'Area: area3\nState: left', 'f488-area3-cleanup')

    def test_native_f4_q1_stale_retry_same_idempotency_key_and_q2_chain_over_http(self):
        self.deployment(operators=['ops'], coordinator_writes=True, independent_approval=False)
        h = self.harness
        self._init_linked_area('area5')
        try:
            def clean_body(key, **kw):
                b = payload(key=key, owner_project='area5', **kw)
                for k in ('operation', 'operation_id', 'schema_version', 'revision', 'expected_sha256'):
                    b.pop(k, None)
                return b
            def propose_and_accept(key, tag, **kw):
                b = clean_body(key, **kw)
                p = h.request('POST', '/v1/projects/pp/interfaces', b, token=self.owner, key=tag + '-p')
                self.assertEqual(201, p.status, p.data)
                a = h.request('POST', '/v1/projects/pp/interfaces/%s/accept' % key,
                              {'expected_revision': 1, 'record_sha256': p.data['sha256'], 'evidence': 'ok'},
                              token=self.owner, key=tag + '-a')
                self.assertEqual(200, a.status, a.data)
                return b
            def retire_over_http(key, base_body, tag):
                cur = h.request('GET', '/v1/projects/pp/interfaces/%s' % key, token=self.owner).data['record']
                d = h.request('POST', '/v1/projects/pp/interfaces/%s/revisions' % key,
                              dict(base_body, revision=cur['revision'] + 1, expected_sha256=cur['sha256'],
                                   state='retired'),
                              token=self.owner, key=tag + '-rd')
                self.assertEqual(200, d.status, d.data)
                a = h.request('POST', '/v1/projects/pp/interfaces/%s/accept' % key,
                              {'expected_revision': cur['revision'] + 1, 'record_sha256': d.data['sha256'],
                               'evidence': 'retire'},
                              token=self.owner, key=tag + '-ra')
                self.assertEqual(200, a.status, a.data)
                self.assertEqual('retired', a.data['lifecycle'])

            # Part 1 (P488F4 S3 / Q1): stale revival draft refused on retry with SAME Idempotency-Key after v2 retires.
            b1 = propose_and_accept('iface.q1.v1', 'f488-q1-v1')
            b2 = propose_and_accept('iface.q1.v2', 'f488-q1-v2', name='Quotes v2', replaces='iface.q1.v1')
            dep_v1 = h.request('GET', '/v1/projects/pp/interfaces/iface.q1.v1', token=self.owner).data['record']
            stale_draft = h.request('POST', '/v1/projects/pp/interfaces/iface.q1.v1/revisions',
                                    dict(b1, revision=dep_v1['revision'] + 1, expected_sha256=dep_v1['sha256'],
                                         compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                                         meaning='Stale HTTP revival', state='accepted'),
                                    token=self.owner, key='f488-q1-stale-draft')
            self.assertEqual(200, stale_draft.status, stale_draft.data)
            accept_body = {'expected_revision': dep_v1['revision'] + 1,
                           'record_sha256': stale_draft.data['sha256'], 'evidence': 'revive'}
            ref1 = h.request('POST', '/v1/projects/pp/interfaces/iface.q1.v1/accept', accept_body,
                             token=self.owner, key='f488-q1-same-key')
            self.assertEqual(409, ref1.status, ref1.data)
            self.assertIn('iface.q1.v2', ref1.data['error']['message'])
            retire_over_http('iface.q1.v2', b2, 'f488-q1-v2-ret')
            # Retry EXACT same accept with SAME Idempotency-Key -> MUST STILL BE 409 with zero native delta.
            before_retry = self.r.bd('export', '--all').stdout
            ref2 = h.request('POST', '/v1/projects/pp/interfaces/iface.q1.v1/accept', accept_body,
                             token=self.owner, key='f488-q1-same-key')
            self.assertEqual(409, ref2.status, ref2.data)
            self.assertIn('iface.q1.v2', ref2.data['error']['message'])
            self.assertEqual(before_retry, self.r.bd('export', '--all').stdout)
            self.assertEqual('deprecated', h.request('GET', '/v1/projects/pp/interfaces/iface.q1.v1',
                                                     token=self.owner).data['lifecycle'])
            # Fresh revival drafted AFTER v2 retired -> 200 accepted.
            fresh_draft = h.request('POST', '/v1/projects/pp/interfaces/iface.q1.v1/revisions',
                                    dict(b1, revision=dep_v1['revision'] + 2, expected_sha256=stale_draft.data['sha256'],
                                         compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                                         meaning='Fresh HTTP revival after v2 retired', state='accepted'),
                                    token=self.owner, key='f488-q1-fresh-draft')
            self.assertEqual(200, fresh_draft.status, fresh_draft.data)
            fresh_acc = h.request('POST', '/v1/projects/pp/interfaces/iface.q1.v1/accept',
                                  {'expected_revision': dep_v1['revision'] + 2,
                                   'record_sha256': fresh_draft.data['sha256'], 'evidence': 'revive fresh'},
                                  token=self.owner, key='f488-q1-fresh-acc')
            self.assertEqual(200, fresh_acc.status, fresh_acc.data)
            self.assertEqual('accepted', fresh_acc.data['lifecycle'])

            # Part 2 (P488F4 S6 / Q2): transitive chain v1 <- v2 <- v3 over HTTP.
            c1 = propose_and_accept('iface.q2.v1', 'f488-q2-v1')
            c2 = propose_and_accept('iface.q2.v2', 'f488-q2-v2', name='Quotes v2', replaces='iface.q2.v1')
            c3 = propose_and_accept('iface.q2.v3', 'f488-q2-v3', name='Quotes v3', replaces='iface.q2.v2')
            retire_over_http('iface.q2.v2', c2, 'f488-q2-v2-ret')
            dep_c1 = h.request('GET', '/v1/projects/pp/interfaces/iface.q2.v1', token=self.owner).data['record']
            c1_stale = h.request('POST', '/v1/projects/pp/interfaces/iface.q2.v1/revisions',
                                 dict(c1, revision=dep_c1['revision'] + 1, expected_sha256=dep_c1['sha256'],
                                      compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                                      meaning='HTTP revival while v3 accepted', state='accepted'),
                                 token=self.owner, key='f488-q2-stale-draft')
            self.assertEqual(200, c1_stale.status, c1_stale.data)
            c1_acc_body = {'expected_revision': dep_c1['revision'] + 1,
                           'record_sha256': c1_stale.data['sha256'], 'evidence': 'revive vs v3'}
            before_q2 = self.r.bd('export', '--all').stdout
            q2_ref = h.request('POST', '/v1/projects/pp/interfaces/iface.q2.v1/accept', c1_acc_body,
                               token=self.owner, key='f488-q2-same-key')
            self.assertEqual(409, q2_ref.status, q2_ref.data)
            self.assertIn('iface.q2.v3', q2_ref.data['error']['message'])
            self.assertEqual(before_q2, self.r.bd('export', '--all').stdout)
            # Retire v3 too -> retrying stale draft still 409; fresh post-retirement draft succeeds.
            retire_over_http('iface.q2.v3', c3, 'f488-q2-v3-ret')
            q2_retry = h.request('POST', '/v1/projects/pp/interfaces/iface.q2.v1/accept', c1_acc_body,
                                 token=self.owner, key='f488-q2-same-key')
            self.assertEqual(409, q2_retry.status, q2_retry.data)
            self.assertIn('iface.q2.v3', q2_retry.data['error']['message'])
            c1_fresh = h.request('POST', '/v1/projects/pp/interfaces/iface.q2.v1/revisions',
                                 dict(c1, revision=dep_c1['revision'] + 2, expected_sha256=c1_stale.data['sha256'],
                                      compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                                      meaning='HTTP fresh revival after v2 and v3 retired', state='accepted'),
                                 token=self.owner, key='f488-q2-fresh-draft')
            self.assertEqual(200, c1_fresh.status, c1_fresh.data)
            c1_ok = h.request('POST', '/v1/projects/pp/interfaces/iface.q2.v1/accept',
                              {'expected_revision': dep_c1['revision'] + 2,
                               'record_sha256': c1_fresh.data['sha256'], 'evidence': 'revive ok'},
                              token=self.owner, key='f488-q2-fresh-acc')
            self.assertEqual(200, c1_ok.status, c1_ok.data)
            self.assertEqual('accepted', c1_ok.data['lifecycle'])
        finally:
            self._update_link_state('pp', 'program.area.area5', 'Area: area5\nState: left', 'f488-area5-cleanup')
