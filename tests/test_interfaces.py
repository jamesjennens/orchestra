"""Interface slice3a: actual shared-kind lifecycle and caller-scoped graph checks."""
import datetime
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

KIT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(KIT));sys.path.insert(0,str(KIT/'tests'))
import interface_records as ir
import capability_records as cr
import reference_records as rr
from requirements import content_hash
from test_reference_records import RefNative, acceptance, OPERATOR
from test_capability_records import entry as cap_entry


def payload(**changes):
    value={'schema_version':1,'operation':'propose','operation_id':'interface-1','revision':1,
           'expected_sha256':None,'key':'iface.quotes.v1','name':'Quotes','meaning':'Synthetic quotes',
           'owner_project':'area','owner':'person:example','schema':{'type':'repo-path','path':'schema.json',
           'commit':'1'*40,'anchor':None,'media_type':'application/schema+json','sha256':'2'*64},
           'compatibility':{'rule':'additive-within-major','change':'initial'},'replaces':None,
           'state':'accepted','review_by':(datetime.date.today()+datetime.timedelta(days=90)).isoformat(),'tags':[]}
    value.update(changes);return value


class InterfaceCase(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'prog';self.path.mkdir()
        self.native=RefNative();self.area=RefNative()
        self.projects={'prog':self.native.rows,'area':self.area.rows}
        for native,path,key,text in [(self.native,self.path,'program.area.area','Area: area\nState: in'),
                                      (self.area,self.path.parent/'area','program.member-of','Program: prog\nState: in')]:
            path.mkdir(exist_ok=True);native.seed('decision-42',issue_type='decision');native.actor=OPERATOR
            rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'link-'+key,
              'key':key,'title':'Link','statement':text,'authority':{'type':'decision','id':'decision-42'},
              'owner':'person:example','review_by':(datetime.date.today()+datetime.timedelta(days=90)).isoformat(),'tags':[],'decisions':[],
              'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,native,path,
              operator=True,operators=[OPERATOR])
        self.native.calls.clear()

    def context(self,may=None):
        return ir.ProgramContext('prog',lambda name:self.projects.get(name),operators=[OPERATOR],may_propose=may)

    def apply(self,p,actor=OPERATOR,operator=False,ctx=None):
        self.native.actor=actor
        with ir.context(ctx or self.context()):
            return ir.apply_native(p,actor,self.native,self.path,operator=operator,operators=[OPERATOR])

    def entry(self):return ir.get(self.native.rows,'iface.quotes.v1',[OPERATOR])

    def accept(self,p=None,operation='accept-1',ctx=None):
        draft=self.entry()['proposed'] if p is None else p
        return self.apply({'schema_version':1,'operation':'accept','operation_id':operation,
            'key':draft['key'],'revision':draft['revision'],'record_sha256':draft['sha256'],
            'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,True,ctx=ctx)

    def test_shared_anchor_draft_accept_exact_replay_and_reserved_visibility(self):
        from reserved_comments import is_record_anchor,is_record_comment,reserved_match
        proposed=self.apply(payload());draft=self.entry()['proposed']
        self.assertEqual('draft',self.entry()['lifecycle'])
        result=self.accept();self.assertEqual(2,result['revision'])
        writes=len(self.native.writes());self.accept(draft)
        self.assertEqual(writes,len(self.native.writes()))
        selected=self.entry();self.assertEqual('accepted',selected['lifecycle'])
        self.assertEqual('compatibility-unverified',selected['compatibility'])
        row=next(r for r in self.native.rows if r['id']==proposed['native_id'])
        self.assertTrue(is_record_anchor(row))
        self.assertTrue(is_record_comment(ir.ENTRY_PREFIX+'anything'))
        self.assertIsNotNone(reserved_match(ir.ENTRY_PREFIX+'{}'))

    def test_closed_schema_hash_and_bad_pins_refused_without_write(self):
        for changes in [{'key':'iface.x.v0'},{'compatibility':{'rule':'additive-within-major','change':'breaking'}},
                        {'schema':dict(payload()['schema'],commit='main')},{'owner':'session-1234'},
                        {'state':'unknown'},{'review_by':'2099-99-99'}]:
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.apply(payload(**changes))
        self.assertEqual([],self.native.writes())
        rec=ir.entry_record(payload(),1,'draft');rec['meaning']='changed'
        with self.assertRaisesRegex(ValueError,'hash'):ir.validate_entry(rec)

    def test_cas_and_first_initial_then_additive_only(self):
        self.apply(payload());self.accept();rec=self.entry()['record']
        changes=payload(operation='revise',operation_id='revise-3',revision=3,expected_sha256=rec['sha256'])
        self.apply(changes)
        writes=len(self.native.writes())
        with self.assertRaisesRegex(ValueError,'additive'):self.accept(operation='bad-initial')
        self.assertEqual(writes,len(self.native.writes()))
        changes.update(operation_id='revise-4',revision=4,expected_sha256=self.entry()['proposed']['sha256'],
                       compatibility={'rule':'additive-within-major','change':'additive'},meaning='additive synthetic change')
        self.apply(changes);self.accept(operation='accept-4')
        self.assertEqual('additive synthetic change',self.entry()['record']['meaning'])
        with self.assertRaises(ValueError):self.apply(dict(changes,operation_id='stale',meaning='different stale content'))

    def test_retire_is_state_only_complete_and_consumer_free(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        retirement=payload(operation='revise',operation_id='retire-draft',revision=3,
                           expected_sha256=record['sha256'],state='retired')
        self.apply(retirement)
        # A current accepted consumer in the linked area blocks retirement, regardless of the pinned minor.
        self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='consumer',interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
                      acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        writes=len(self.native.writes())
        with self.assertRaisesRegex(ValueError,'current consumers'):self.accept(operation='refused-consumer')
        self.assertEqual(writes,len(self.native.writes()))
        del self.projects['area']
        with self.assertRaises(ValueError):self.accept(operation='refused-hidden')
        self.projects['area']=self.area.rows
        self.area.rows[:]=[r for r in self.area.rows if 'capability' not in r.get('labels',[])]
        self.accept(operation='retire-ok');self.assertEqual('retired',self.entry()['lifecycle'])

    def test_interface_free_capability_staff_turnover_and_retirement_never_block_interface_retirement(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        uid='usr_'+'d'*16
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'area':{uid:'coordinator'}}}
        ctx=self.context();ctx.set_authority(state);self.area.actor=uid
        plain=cap_entry(operation='draft',operation_id='plain-coordinator',acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(plain,uid,self.area,self.path.parent/'area',operator=True,web_coordinator=True,operators=[OPERATOR])
        self.assertTrue(ctx.usage()[1]['complete'])
        # A second plain capability was retired while this person still coordinated.
        # Both its old acceptance and retirement become role-inert on departure.
        retired_plain=cap_entry(operation='draft',operation_id='plain-old',key='plain.old',
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(retired_plain,uid,self.area,self.path.parent/'area',operator=True,web_coordinator=True,operators=[OPERATOR])
        old_plain=cr.KIND.find_entry(self.area.rows,'plain.old',[OPERATOR])['record']
        cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'plain-old-retire','key':'plain.old',
            'revision':old_plain['revision'],'record_sha256':old_plain['sha256'],'successor':plain['key'],
            'acceptance_state':'superseded','acceptance':acceptance()},uid,self.area,self.path.parent/'area',
            operator=True,web_coordinator=True,operators=[OPERATOR])
        state['memberships']['area'][uid]='contributor'
        self.assertTrue(ctx.usage()[1]['complete'])
        self.assertEqual([],ctx.usage()[0])
        self.assertIn('orphan',ir.flags(record,[],ctx.usage()[1]['complete']))
        self.area.actor=OPERATOR
        cr.apply_native(cap_entry(operation_id='plain-successor',key='plain.successor'),OPERATOR,self.area,self.path.parent/'area',operators=[OPERATOR])
        old=cr.KIND.find_entry(self.area.rows,plain['key'],[OPERATOR])['record']
        cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'plain-retire','key':plain['key'],
            'revision':old['revision'],'record_sha256':old['sha256'],'successor':'plain.successor',
            'acceptance_state':'superseded','acceptance':acceptance()},OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        retired=cr.KIND.find_entry(self.area.rows,plain['key'],[OPERATOR])['record']
        with self.assertRaisesRegex(ValueError,'retired'):
            cr.apply_native(cap_entry(operation='revise',operation_id='plain-cannot-revise',revision=retired['revision']+1,
                expected_sha256=retired['sha256']),OPERATOR,self.area,self.path.parent/'area',operators=[OPERATOR])
        self.assertTrue(ctx.usage()[1]['complete'])
        self.apply(payload(operation='revise',operation_id='retire-beside-plain',revision=3,
            expected_sha256=record['sha256'],state='retired'),ctx=ctx)
        self.accept(operation='retire-beside-plain-ok',ctx=ctx)
        self.assertEqual('retired',self.entry()['lifecycle'])

    def test_void_repairs_malformed_plain_capability_without_losing_interface_coverage(self):
        from test_record_voids import void_payload
        self.apply(payload());self.accept();record=self.entry()['record'];self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='plain-before-void',acceptance_state='accepted',acceptance=acceptance())
        result=cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        self.assertTrue(self.context().usage()[1]['complete'])
        bad=self.area.add_comment(result['native_id'],cr.ENTRY_PREFIX+'{"not":"valid"}',author='outsider')
        self.assertFalse(self.context().usage()[1]['complete'])
        cr.KIND.apply_void(void_payload(result['native_id'],bad['id'],bad['text'],kind='capability-entry'),
            OPERATOR,self.area,[OPERATOR])
        self.assertTrue(self.context().usage()[1]['complete']);self.assertEqual([],self.context().usage()[0])
        self.apply(payload(operation='revise',operation_id='retire-after-void-repair',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        self.accept(operation='retire-void-repaired');self.assertEqual('retired',self.entry()['lifecycle'])

    def test_void_cannot_hide_an_accepted_real_consumer_declaration(self):
        from test_record_voids import void_payload
        import recovery
        from requirements import canonical_bytes
        self.apply(payload());self.accept();record=self.entry()['record'];self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='consumer-not-voidable',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        result=cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        row=self.area.row(result['native_id']);comment=next(c for c in row['comments'] if cr.parse_entry(c['text']))
        request=void_payload(row['id'],comment['id'],comment['text'],kind='capability-entry')
        before=copy.deepcopy(self.area.rows)
        with self.assertRaisesRegex(ValueError,'well-formed'):cr.KIND.apply_void(request,OPERATOR,self.area,[OPERATOR])
        self.assertEqual(before,self.area.rows)
        # Even a raw planted void is refused by the kind's reader.
        self.area.add_comment(row['id'],recovery.PREFIX+canonical_bytes(request).decode(),author=OPERATOR)
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual(1,len(usage))
        self.apply(payload(operation='revise',operation_id='retire-past-void',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        with self.assertRaisesRegex(ValueError,'current consumers'):self.accept(operation='void-cannot-retire')

    def test_honoured_retirement_with_interface_history_survives_acceptor_demotion(self):
        self.apply(payload());self.accept();record=self.entry()['record'];uid='usr_'+'d'*16
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'area':{uid:'coordinator'}}}
        ctx=self.context();ctx.set_authority(state);self.area.actor=uid
        cap=cap_entry(operation='draft',operation_id='retired-history-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,uid,self.area,self.path.parent/'area',operator=True,web_coordinator=True,operators=[OPERATOR])
        self.assertEqual(1,len(ctx.usage()[0]))
        cr.apply_native(cap_entry(operation_id='retired-history-successor',key='history.successor'),uid,self.area,self.path.parent/'area',operators=[OPERATOR])
        old=cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['record']
        cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'honoured-history-retirement','key':cap['key'],
            'revision':old['revision'],'record_sha256':old['sha256'],'successor':'history.successor',
            'acceptance_state':'superseded','acceptance':acceptance()},uid,self.area,self.path.parent/'area',
            operator=True,web_coordinator=True,operators=[OPERATOR])
        state['memberships']['area'][uid]='contributor'
        self.assertEqual('superseded',cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['state'])
        self.assertTrue(ctx.usage()[1]['complete']);self.assertEqual([],ctx.usage()[0])
        self.apply(payload(operation='revise',operation_id='retire-beside-history',revision=3,
            expected_sha256=record['sha256'],state='retired'),ctx=ctx)
        self.accept(operation='retire-beside-history-ok',ctx=ctx);self.assertEqual('retired',self.entry()['lifecycle'])

    def test_void_of_inert_acceptance_cannot_hide_former_consumer_history(self):
        from test_record_voids import void_payload
        self.apply(payload());self.accept();self.area.actor='ops2'
        cap=cap_entry(operation='draft',operation_id='voidable-inert-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        result=cr.apply_native(cap,'ops2',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,'ops2'])
        row=self.area.row(result['native_id']);comment=next(c for c in row['comments'] if cr.KIND.parse_acceptance(c['text']))
        self.area.actor=OPERATOR
        cr.KIND.apply_void(void_payload(row['id'],comment['id'],comment['text'],kind='capability-acceptance'),
            OPERATOR,self.area,[OPERATOR])
        self.assertFalse(self.context().usage()[1]['complete'],'voiding inert evidence is not withdrawal of its consumer')

    def test_unhonoured_or_unauthorized_retirement_cannot_hide_real_consumption(self):
        self.apply(payload());self.accept();record=self.entry()['record'];self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='unhonoured-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        cr.apply_native(cap_entry(operation_id='unhonoured-successor',key='unhonoured.successor'),OPERATOR,self.area,self.path.parent/'area',operators=[OPERATOR])
        old=cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['record']
        retirement={'schema_version':1,'operation':'retire','operation_id':'unhonoured-retirement','key':cap['key'],
            'revision':old['revision'],'record_sha256':old['sha256'],'successor':'unhonoured.successor',
            'acceptance_state':'superseded','acceptance':acceptance()}
        self.area.actor='intruder';before=copy.deepcopy(self.area.rows)
        with self.assertRaises(ValueError):
            cr.apply_native(retirement,'intruder',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        self.assertEqual(before,self.area.rows);self.assertEqual(1,len(self.context().usage()[0]))
        self.area.actor='ops2'
        cr.apply_native(retirement,'ops2',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,'ops2'])
        honoured=self.context();honoured.operators=[OPERATOR,'ops2']
        row=next(r for r in self.area.rows if r['id']==cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR,'ops2'])['native_id'])
        evidence=next(c for c in row['comments'] if (cr.KIND.parse_acceptance(c['text']) or {}).get('acceptance_state')=='superseded')
        evidence['author']='intruder'  # Raw retirement evidence not authored by its named operator.
        self.assertFalse(honoured.usage()[1]['complete'])
        evidence['author']='ops2'
        self.assertTrue(honoured.usage()[1]['complete']);self.assertEqual([],honoured.usage()[0])
        # The retirement is no longer honoured after its operator is removed.
        self.assertFalse(self.context().usage()[1]['complete'])
        self.apply(payload(operation='revise',operation_id='retire-beside-inert-history',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        with self.assertRaisesRegex(ValueError,'incomplete'):self.accept(operation='unhonoured-refused')

    def test_current_operator_reacceptance_restores_coverage_with_retained_inert_evidence(self):
        self.apply(payload());self.accept();self.area.actor='ops2'
        cap=cap_entry(operation='draft',operation_id='reaccepted-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,'ops2',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,'ops2'])
        old=cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR,'ops2'])['record']
        self.assertFalse(self.context().usage()[1]['complete'])
        self.area.actor=OPERATOR
        cr.apply_native({'schema_version':1,'operation':'accept','operation_id':'current-operator-reaccept',
            'key':cap['key'],'revision':old['revision'],'record_sha256':old['sha256'],
            'acceptance_state':'accepted','acceptance':acceptance(evidence='current operator rechecked the declaration')},
            OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        self.assertEqual(OPERATOR,cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['accepted_by'])
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual(1,len(usage))

    def test_refused_capability_retirement_keeps_consumer_and_blocks_interface_retirement(self):
        self.apply(payload());self.accept();record=self.entry()['record'];self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='party-protected-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        cr.apply_native(cap_entry(operation_id='party-protected-successor',key='party.successor'),OPERATOR,self.area,self.path.parent/'area',operators=[OPERATOR])
        old=cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['record'];before=copy.deepcopy(self.area.rows)
        def denied(*args):raise ValueError('only within a delegation')
        with self.assertRaisesRegex(ValueError,'delegation'):
            cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'refused-party-consumer','key':cap['key'],
                'revision':old['revision'],'record_sha256':old['sha256'],'successor':'party.successor',
                'acceptance_state':'superseded','acceptance':acceptance()},OPERATOR,self.area,self.path.parent/'area',
                operator=True,operators=[OPERATOR],party_check=denied)
        self.assertEqual(before,self.area.rows);self.assertEqual(1,len(self.context().usage()[0]))
        # An unaccepted empty withdrawal draft cannot be retired to evade its live consumer.
        cr.apply_native(cap_entry(operation='revise',operation_id='pending-withdrawal-retire',
            revision=old['revision']+1,expected_sha256=old['sha256'],interfaces=[]),
            OPERATOR,self.area,self.path.parent/'area',operators=[OPERATOR])
        draft=cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['proposed'];before=copy.deepcopy(self.area.rows)
        with self.assertRaisesRegex(ValueError,'live accepted revision'):
            cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'refuse-pending-withdrawal',
                'key':cap['key'],'revision':draft['revision'],'record_sha256':draft['sha256'],
                'successor':'party.successor','acceptance_state':'superseded','acceptance':acceptance()},
                OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        self.assertEqual(before,self.area.rows);self.assertEqual(1,len(self.context().usage()[0]))
        self.apply(payload(operation='revise',operation_id='interface-after-refused-party',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        with self.assertRaisesRegex(ValueError,'current consumers'):self.accept(operation='interface-still-protected')

    def test_duplicate_release_cannot_drop_the_only_accepted_consumer(self):
        self.apply(payload());self.accept();self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='duplicate-protected-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        result=cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        with self.assertRaisesRegex(ValueError,'not duplicated'):
            cr.KIND.release(self.path.parent/'area',result['native_id'],OPERATOR,'probe duplicate',self.area,
                operators=[OPERATOR],duplicate=True)
        other=RefNative();other.actor='other';other_path=self.path.parent/'duplicate';other_path.mkdir()
        made=cr.apply_native(cap_entry(operation_id='other-duplicate'), 'other',other,other_path,operators=[OPERATOR])
        duplicate=copy.deepcopy(other.row(made['native_id']));duplicate['id']='cap-duplicate-1';self.area.rows.append(duplicate)
        before=copy.deepcopy(self.area.rows)
        for override in (False,True):
            with self.subTest(set_aside_evidence=override),self.assertRaises(ValueError):
                cr.KIND.release(self.path.parent/'area',result['native_id'],OPERATOR,'probe duplicate',self.area,
                    operators=[OPERATOR],duplicate=True,set_aside_evidence=override)
            self.assertEqual(before,self.area.rows)
        cr.KIND.release(self.path.parent/'area',duplicate['id'],OPERATOR,'remove draft duplicate',self.area,
            operators=[OPERATOR],duplicate=True)
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual(1,len(usage))

    def _duplicate_consumer(self, actor=OPERATOR):
        self.apply(payload());self.accept()
        self.area.actor=actor
        result=cr.apply_native(cap_entry(operation='draft',operation_id='duplicate-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance()),actor,self.area,self.path.parent/'area',
            operator=True,operators=[OPERATOR,actor])
        return result['native_id']

    def _approved_duplicate(self, source, *, interfaces=None, actor=OPERATOR, native=None):
        native=self.area if native is None else native
        original=native.row(source)
        record=copy.deepcopy(cr.KIND.existing_revisions(original)[1])
        if interfaces is None:
            record.pop('interfaces',None);record['schema_version']=1
        else:
            record['interfaces']=copy.deepcopy(interfaces);record['schema_version']=2
        record['sha256']=content_hash(record);cr.validate_entry(record)
        row=copy.deepcopy(original);row['id']='cap-duplicate-%d'%len(native.rows)
        row['labels']=['capability','capability:accepted',cr.KIND.key_label(record['key'])]
        bound=rr.core.bind_acceptance(acceptance(),record)
        _evidence,body=cr.KIND.acceptance_evidence(bound,row['id'],1,record,actor)
        row['comments']=[{'id':'duplicate-entry','author':actor,'text':cr.KIND.entry_comment(record)},
                         {'id':'duplicate-approval','author':actor,'text':body}]
        native.rows.append(row)
        return row

    def test_duplicate_release_cannot_discard_retained_consumer_even_with_override(self):
        source=self._duplicate_consumer();other=self._approved_duplicate(source)
        before=copy.deepcopy(self.area.rows);writes=len(self.area.writes())
        with self.assertRaisesRegex(ValueError,'retained approved interface declaration'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'unsafe choice',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(before,self.area.rows);self.assertEqual(writes,len(self.area.writes()))
        # The repair remains usable: retain the declaring anchor, release the plain one.
        cr.KIND.release(self.path.parent/'area',other['id'],OPERATOR,'keep the declaration',self.area,
            operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual(1,len(usage))
        record=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='retire-after-safe-repair',revision=3,
                           expected_sha256=record['sha256'],state='retired'))
        with self.assertRaisesRegex(ValueError,'current consumers'):self.accept(operation='refuse-after-repair')

    def test_demoted_operator_duplicate_consumer_keeps_coverage_incomplete(self):
        source=self._duplicate_consumer(actor='departed-operator');other=self._approved_duplicate(source)
        selected=cr.KIND.find_entry(self.area.rows,'review.structured-contribution',[OPERATOR])
        self.assertEqual(other['id'],selected['native_id'])
        self.assertEqual([],selected['record'].get('interfaces',[]))
        before=copy.deepcopy(self.area.rows)
        usage,coverage=self.context().usage();self.assertFalse(coverage['complete'])
        self.assertEqual([],usage);self.assertEqual(before,self.area.rows)
        with self.assertRaisesRegex(ValueError,'retained approved interface declaration'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'inert is not absent',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(before,self.area.rows)
        record=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='retire-after-demotion',revision=3,
                           expected_sha256=record['sha256'],state='retired'))
        with self.assertRaisesRegex(ValueError,'incomplete'):self.accept(operation='refuse-demotion')

    def test_equivalent_approved_duplicate_preserves_declaration_and_repairs_inert_anchor(self):
        source=self._duplicate_consumer(actor='departed-operator')
        other=self._approved_duplicate(source,interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}])
        self.assertFalse(self.context().usage()[1]['complete'])
        released=cr.KIND.release(self.path.parent/'area',source,OPERATOR,'preserve the approved copy',self.area,
            operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(other['id'],released['selected_after'])
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual(1,len(usage))
        audit=self.area.row(source)['comments'][-1]['text']
        self.assertIn('interface declarations preserved',audit)

    def test_a_draft_copy_cannot_preserve_an_approved_declaration_for_release(self):
        source=self._duplicate_consumer();other=self._approved_duplicate(source)
        record=copy.deepcopy(cr.KIND.existing_revisions(other)[1])
        record.update(revision=2,acceptance_state='draft',schema_version=2,
                      interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}])
        record['sha256']=content_hash(record)
        other['comments'].append({'id':'unapproved-copy','author':'writer','text':cr.KIND.entry_comment(record)})
        with self.assertRaisesRegex(ValueError,'retained approved interface declaration'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'a draft is not preservation',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)

    def _refuse_different_declaration(self,item):
        source=self._duplicate_consumer();self._approved_duplicate(source,interfaces=[item])
        before=copy.deepcopy(self.area.rows)
        with self.assertRaisesRegex(ValueError,'retained approved interface declaration'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'different declaration',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(before,self.area.rows)

    def test_preservation_requires_the_same_pinned_revision(self):
        self._refuse_different_declaration({'iface':'iface:prog/iface.quotes.v1@3','role':'consumes'})

    def test_preservation_requires_the_same_role(self):
        self._refuse_different_declaration({'iface':'iface:prog/iface.quotes.v1@2','role':'provides'})

    def test_preservation_requires_the_same_project(self):
        self._refuse_different_declaration({'iface':'iface:other/iface.quotes.v1@2','role':'consumes'})

    def test_preservation_requires_the_same_interface_key(self):
        self._refuse_different_declaration({'iface':'iface:prog/iface.other.v1@2','role':'consumes'})

    def test_local_and_explicit_interface_tokens_preserve_the_same_declaration(self):
        self.native.actor=OPERATOR
        result=cr.apply_native(cap_entry(operation='draft',operation_id='local-consumer',
            interfaces=[{'iface':'iface:iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance()),OPERATOR,self.native,self.path,
            operator=True,operators=[OPERATOR])
        other=self._approved_duplicate(result['native_id'],native=self.native,
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}])
        self.assertEqual(
            ir.retained_interface_declarations(cr.KIND,self.native.row(result['native_id']),'prog'),
            ir.retained_interface_declarations(cr.KIND,other,'prog'))
        cr.KIND.release(self.path,result['native_id'],OPERATOR,'equivalent pinned tokens',self.native,
            operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(other['id'],cr.KIND.find_entry(self.native.rows,'review.structured-contribution',[OPERATOR])['native_id'])

    def test_malformed_hidden_duplicate_is_not_complete_coverage(self):
        source=self._duplicate_consumer(actor='departed-operator');self._approved_duplicate(source)
        row=self.area.row(source)
        row['comments'].append({'id':'damaged','author':'writer','text':cr.KIND.entry_prefix+'{bad'})
        self.assertFalse(self.context().usage()[1]['complete'])

    def test_lookup_label_inventory_includes_a_hidden_anchor_without_its_type_label(self):
        source=self._duplicate_consumer(actor='departed-operator');other=self._approved_duplicate(source)
        row=self.area.row(source);row['labels'].remove('capability')
        selected=cr.KIND.entry_view(other,[OPERATOR])
        self.assertEqual('incomplete',self.context().coverage_state(cr.KIND,selected,'area'))

    def test_voiding_hidden_approval_does_not_erase_its_retained_declaration(self):
        from test_record_voids import void_payload
        source=self._duplicate_consumer(actor='departed-operator');self._approved_duplicate(source)
        row=self.area.row(source)
        approval=next(c for c in row['comments'] if cr.KIND.parse_acceptance(c['text']) is not None)
        # Inventory uses retained comments, not the live-row projection after a void.
        self.area.actor=OPERATOR
        cr.KIND.apply_void(void_payload(row['id'],approval['id'],approval['text'],kind='capability-acceptance'),
                           OPERATOR,self.area,[OPERATOR])
        self.assertFalse(self.context().usage()[1]['complete'])

    def test_retained_approval_requires_exact_record_and_native_author_binding(self):
        source=self._duplicate_consumer();original=self.area.row(source)
        self.assertEqual(1,len(cr.KIND.retained_approved_revisions(original)))
        for change in ('author','id','key','record_sha256'):
            with self.subTest(change=change):
                row=copy.deepcopy(original)
                comment=next(c for c in row['comments'] if cr.KIND.parse_acceptance(c['text']) is not None)
                evidence=cr.KIND.parse_acceptance(comment['text'])
                if change=='author':comment['author']='not-the-approver'
                else:
                    evidence[change]={'id':'another-anchor','key':'other.key','record_sha256':'0'*64}[change]
                    evidence['sha256']=content_hash(evidence)
                    comment['text']=cr.KIND.acceptance_prefix+rr.canonical_bytes(evidence).decode()
                self.assertIsNotNone(cr.KIND.parse_acceptance(comment['text']))
                self.assertEqual([],cr.KIND.retained_approved_revisions(row))

    def _append_duplicate_approval(self,row,**changes):
        record=copy.deepcopy(cr.KIND.existing_revisions(row)[1])
        record.update(revision=2,**changes);record['sha256']=content_hash(record)
        bound=rr.core.bind_acceptance(acceptance(),record)
        _,body=cr.KIND.acceptance_evidence(bound,row['id'],2,record,OPERATOR)
        row['comments'] += [{'id':'second-entry','author':OPERATOR,'text':cr.KIND.entry_comment(record)},
                            {'id':'second-approval','author':OPERATOR,'text':body}]
        return record

    def test_withdrawn_historical_copy_cannot_preserve_live_consumer_or_write_false_audit(self):
        source=self._duplicate_consumer()
        other=self._approved_duplicate(source,interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}])
        self._append_duplicate_approval(other,interfaces=[])
        before=copy.deepcopy(self.area.rows)
        with self.assertRaisesRegex(ValueError,'withdrawn historical copy'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'A withdrawn copy is not preservation',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(before,self.area.rows)
        self.assertFalse(any('interface declarations preserved' in c['text'] for c in self.area.row(source)['comments']))
        # The refusal's next step really works: release B and retain declaring A.
        cr.KIND.release(self.path.parent/'area',other['id'],OPERATOR,'Retain the declaring anchor',self.area,
            operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual(1,len(usage))
        self.assertIn('interface declarations preserved on remaining anchors: 1',self.area.row(other['id'])['comments'][-1]['text'])
        current=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='still-live-consumer',revision=3,expected_sha256=current['sha256'],state='retired'))
        with self.assertRaisesRegex(ir.Refusal,'current consumers'):self.accept(operation='still-live-consumer-accept')

    def test_voided_newer_copy_is_not_preservation_of_a_current_consumer(self):
        from test_record_voids import void_payload
        source=self._duplicate_consumer();other=self._approved_duplicate(source)
        self._append_duplicate_approval(other,interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],schema_version=2)
        # Only an inert approval may be voided; an honoured acceptance is not
        # withdrawn by the repair API. Retain its exact author/operator binding.
        approval=other['comments'][-1]
        evidence=cr.KIND.parse_acceptance(approval['text'])
        evidence['operator']='departed-operator';evidence['sha256']=content_hash(evidence)
        approval.update(author='departed-operator',text=cr.KIND.acceptance_prefix+rr.canonical_bytes(evidence).decode())
        self.area.actor=OPERATOR
        cr.KIND.apply_void(void_payload(other['id'],approval['id'],approval['text'],kind='capability-acceptance'),OPERATOR,self.area,[OPERATOR])
        before=copy.deepcopy(self.area.rows)
        with self.assertRaisesRegex(ValueError,'retained approved interface declaration'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'A voided copy is not preservation',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(before,self.area.rows)

    def _retire_before_duplicate(self,source,actor=OPERATOR):
        self.area.actor=OPERATOR
        cr.apply_native(cap_entry(key='release.successor',operation_id='release-successor'),OPERATOR,self.area,
            self.path.parent/'area',operators=[OPERATOR,actor])
        current=cr.KIND.find_entry(self.area.rows,'review.structured-contribution',[OPERATOR,actor])['record']
        self.area.actor=actor
        cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'release-source-retirement',
            'key':current['key'],'revision':current['revision'],'record_sha256':current['sha256'],
            'successor':'release.successor','acceptance_state':'superseded','acceptance':acceptance()},
            actor,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,actor])

    def test_honoured_retired_anchor_release_does_not_claim_historical_preservation(self):
        source=self._duplicate_consumer();self._retire_before_duplicate(source)
        other=self._approved_duplicate(source);self.area.actor=OPERATOR
        try:
            result=cr.KIND.release(self.path.parent/'area',source,OPERATOR,'Already retired before the duplicate',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        except ValueError as error:
            self.fail('An honoured retirement must permit duplicate repair: %s'%error)
        self.assertEqual(other['id'],result['selected_after'])
        audit=self.area.row(source)['comments'][-1]['text']
        self.assertIn('honoured retirement',audit);self.assertNotIn('interface declarations preserved',audit)
        usage,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual([],usage)

    def test_inert_retirement_does_not_waive_retained_declaration_preservation(self):
        source=self._duplicate_consumer(actor='departed-operator');self._retire_before_duplicate(source,actor='departed-operator')
        self._approved_duplicate(source);self.area.actor=OPERATOR
        before=copy.deepcopy(self.area.rows)
        with self.assertRaisesRegex(ValueError,'retained approved interface declaration'):
            cr.KIND.release(self.path.parent/'area',source,OPERATOR,'An inert retirement is not withdrawal',self.area,
                operators=[OPERATOR],duplicate=True,set_aside_evidence=True)
        self.assertEqual(before,self.area.rows);self.assertFalse(self.context().usage()[1]['complete'])

    def test_key_label_inventory_is_built_once_per_read_not_per_capability(self):
        from unittest.mock import patch
        for i in range(20000):self.area.rows.append({'id':'ordinary-%d'%i,'labels':[],'comments':[]})
        entries=[]
        for i in range(200):
            record=cr.entry_record(cap_entry(key='scale.item%d'%i),1,'accepted');identity='scale-%d'%i
            _,body=cr.KIND.acceptance_evidence(rr.core.bind_acceptance(acceptance(),record),identity,1,record,OPERATOR)
            row={'id':identity,'labels':['capability','capability:accepted',cr.KIND.key_label(record['key'])],
                 'comments':[{'id':'e%d'%i,'author':OPERATOR,'text':cr.KIND.entry_comment(record)},
                             {'id':'a%d'%i,'author':OPERATOR,'text':body}]}
            self.area.rows.append(row);entries.append(cr.KIND.entry_view(row,[OPERATOR]))
        original=cr.KIND.key_labels;calls=[0]
        def counted(row):calls[0]+=1;return original(row)
        size=len(self.area.rows)
        with patch.object(cr.KIND,'key_labels',new=counted):
            context=self.context()
            for entry in entries:self.assertEqual('never-accepted',context.coverage_state(cr.KIND,entry,'area'))
            first=calls[0];self.assertGreaterEqual(first,size);self.assertLessEqual(first,size+20*len(entries))
            for entry in entries:context.coverage_state(cr.KIND,entry,'area')
            self.assertLessEqual(calls[0]-first,20*len(entries))
            before=calls[0];fresh=self.context()
            for entry in entries:fresh.coverage_state(cr.KIND,entry,'area')
            self.assertGreaterEqual(calls[0]-before,size);self.assertLessEqual(calls[0]-before,size+20*len(entries))
            context.may_read=lambda project:False
            self.assertEqual('incomplete',context.coverage_state(cr.KIND,entries[0],'area'))

    def test_inventory_row_lookup_with_unreadable_identity_is_incomplete(self):
        source=self._duplicate_consumer();entry=cr.KIND.entry_view(self.area.row(source),[OPERATOR])
        entry['native_id']=['not-an-id']
        self.assertEqual('incomplete',self.context().coverage_state(cr.KIND,entry,'area'))

    def _probe_capability_retire_reconcile(self,after):
        from unittest.mock import patch
        self.apply(payload());self.accept();self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='reconcile-consumer',
            interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        made=cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        cr.apply_native(cap_entry(operation_id='reconcile-successor',key='reconcile.successor'),OPERATOR,self.area,self.path.parent/'area',operators=[OPERATOR])
        old=cr.KIND.find_entry(self.area.rows,cap['key'],[OPERATOR])['record'];original=self.area.__class__.__call__
        def cut(native,args):
            if args[:2]==['comments','add'] and len(args)>3:
                record=cr.parse_entry(args[3])
                if record and record['acceptance_state']=='superseded':
                    if after:original(native,args)
                    raise RuntimeError('retirement revision cut')
            return original(native,args)
        with patch.object(self.area.__class__,'__call__',cut),self.assertRaisesRegex(RuntimeError,'retirement revision cut'):
            cr.apply_native({'schema_version':1,'operation':'retire','operation_id':'probe-retire-reconcile','key':cap['key'],
                'revision':old['revision'],'record_sha256':old['sha256'],'successor':'reconcile.successor',
                'acceptance_state':'superseded','acceptance':acceptance()},OPERATOR,self.area,self.path.parent/'area',
                operator=True,operators=[OPERATOR])
        before=copy.deepcopy(self.area.rows);count=len(self.context().usage()[0]);self.assertEqual(0 if after else 1,count)
        cr.reconcile(self.path.parent/'area','probe-retire-reconcile',OPERATOR,'confirm native state','complete',self.area,
            issue_id=made['native_id'],operators=[OPERATOR])
        self.assertEqual(before,self.area.rows);self.assertEqual(count,len(self.context().usage()[0]))

    def test_retire_reconcile_cannot_hide_consumer_when_revision_never_landed(self):
        self._probe_capability_retire_reconcile(False)

    def test_retire_reconcile_only_confirms_already_landed_retirement(self):
        self._probe_capability_retire_reconcile(True)

    def test_consumer_capability_acceptor_role_loss_is_incomplete_and_refuses_retirement(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        uid='usr_'+'d'*16
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'area':{uid:'coordinator'}}}
        ctx=self.context();ctx.set_authority(state);self.area.actor=uid
        cap=cap_entry(operation='draft',operation_id='person-consumer',interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,uid,self.area,self.path.parent/'area',operator=True,web_coordinator=True,operators=[OPERATOR])
        self.assertTrue(ctx.usage()[1]['complete']);self.assertEqual(1,len(ctx.usage()[0]))
        state['memberships']['area'][uid]='contributor'
        self.assertFalse(ctx.usage()[1]['complete'])
        self.apply(payload(operation='revise',operation_id='retire-role-lost',revision=3,
            expected_sha256=record['sha256'],state='retired'),ctx=ctx)
        before=copy.deepcopy(self.native.rows)
        with self.assertRaisesRegex(ValueError,'incomplete'):self.accept(operation='refuse-role-lost',ctx=ctx)
        self.assertEqual(before,self.native.rows)

    def test_accepted_major_cannot_change_replaces_with_same_defining_owner(self):
        self.apply(payload());self.accept()
        self.apply(payload(key='iface.quotes.v2',replaces='iface.quotes.v1',operation_id='replacement-major'))
        second=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        self.accept(second,operation='replacement-accept')
        current=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['record']
        self.apply(payload(operation='revise',key=current['key'],operation_id='replacement-change',
            revision=current['revision']+1,expected_sha256=current['sha256'],replaces=None,
            compatibility={'rule':'additive-within-major','change':'additive'}))
        draft=ir.get(self.native.rows,current['key'],[OPERATOR])['proposed'];before=copy.deepcopy(self.native.rows)
        with self.assertRaisesRegex(ValueError,'replacement'):self.accept(draft,operation='replacement-refused')
        self.assertEqual(before,self.native.rows)

    def test_proposer_loses_source_coordination_and_link_refused(self):
        with self.assertRaisesRegex(ValueError,'coordination'):self.apply(payload(),ctx=self.context(lambda p:False))
        self.assertEqual([],self.native.writes())
        self.projects['area']=None
        with self.assertRaisesRegex(ValueError,'linked'):self.apply(payload())
        self.assertEqual([],self.native.writes())

    def test_capability_v1_bytes_preserved_v2_closed_links_and_old_versions(self):
        original=cr.entry_record(cap_entry(),1,'draft')
        body=cr.ENTRY_PREFIX+__import__('requirements').canonical_bytes(original).decode()
        self.assertEqual(original,cr.parse_entry(body))
        links=[{'iface':'iface:prog/iface.quotes.v1@2','role':'provides'}]
        v2=cr.entry_record(cap_entry(interfaces=links),1,'draft')
        self.assertEqual(2,v2['schema_version']);self.assertEqual(links,v2['interfaces'])
        self.assertEqual(v2,cr.parse_entry(cr.ENTRY_V2_PREFIX+__import__('requirements').canonical_bytes(v2).decode()))
        self.assertIsNone(cr.parse_entry(cr.ENTRY_V2_PREFIX+__import__('requirements').canonical_bytes(original).decode()))
        for bad in [[links[0],links[0]],[{'iface':'iface:prog/iface.quotes.v1','role':'consumes'}],
                    [{'iface':'iface:prog/iface.quotes.v1@2','role':'other'}]]:
            with self.assertRaises(ValueError):cr.entry_record(cap_entry(interfaces=bad),1,'draft')

    def test_iface_qualified_resolution_and_no_hidden_read(self):
        from briefing import ContextPointers,parse_context_pointers
        import trace_read
        self.apply(payload());self.accept()
        self.assertEqual([],parse_context_pointers('iface:prog/iface.quotes.v1 iface:prog/iface.quotes.v0@2'))
        p=parse_context_pointers('iface:prog/iface.quotes.v1@2')[0]
        here=ContextPointers(self.native.rows,'prog',[OPERATOR])
        self.assertEqual('live',here.resolve(p)['state'])
        outsider=ContextPointers(self.native.rows,'other',[OPERATOR])
        self.assertEqual('cross-project',outsider.resolve(p)['state'])
        calls=[];load=trace_read.others_loader(set(),lambda p:calls.append(p))
        self.assertIsNone(load('prog'));self.assertEqual([],calls)
        hidden=ContextPointers(self.native.rows,'prog',[OPERATOR],can_read=lambda row:False)
        self.assertNotEqual('live',hidden.resolve(p)['state'])

    def test_provider_minima_flags_and_incomplete_coverage_no_absence_claim(self):
        record=ir.entry_record(payload(),2,'accepted')
        usage=[{'key':record['key'],'role':'consumes','minimum':3}]
        self.assertIn('no-provider',ir.flags(record,usage,True))
        self.assertNotIn('no-provider',ir.flags(record,usage,False))
        usage.append({'key':record['key'],'role':'provides','minimum':4})
        self.assertNotIn('no-provider',ir.flags(record,usage,True))
        self.assertIn('orphan',ir.flags(record,[],True))
        self.assertNotIn('orphan',ir.flags(record,[],False))

    def test_new_major_deprecates_only_predecessor_state_and_exact_retry(self):
        self.apply(payload());self.accept();old=self.entry()['record']
        self.apply(payload(key='iface.quotes.v2',replaces='iface.quotes.v1',operation_id='major2'))
        proposed=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        self.accept(proposed,operation='accept-major2')
        after=self.entry()['record']
        self.assertEqual('deprecated',after['state'])
        self.assertEqual('iface.quotes.v2',self.entry()['replacement'])
        self.assertEqual({k:old[k] for k in ir.CONTENT_FIELDS if k!='state'},
                         {k:after[k] for k in ir.CONTENT_FIELDS if k!='state'})
        count=len(self.native.writes());self.accept(proposed,operation='accept-major2')
        self.assertEqual(count,len(self.native.writes()))

    def test_deprecation_cut_between_evidence_and_revision_retries_without_duplicates(self):
        self.apply(payload());self.accept()
        self.apply(payload(key='iface.quotes.v2',replaces='iface.quotes.v1',operation_id='cut-major2'))
        proposed=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        original=self.native.__class__.__call__;fired=[]
        from unittest.mock import patch
        def cut(native,args):
            if args[:2]==['comments','add'] and len(args)>3 and args[3].startswith(ir.ENTRY_PREFIX):
                record=ir.parse_entry(args[3])
                if record and record['state']=='deprecated' and not fired:
                    fired.append(True);raise RuntimeError('synthetic cut before predecessor revision')
            return original(native,args)
        with patch.object(self.native.__class__,'__call__',cut):
            with self.assertRaisesRegex(RuntimeError,'synthetic cut'):self.accept(proposed,operation='cut-accept2')
        self.accept(proposed,operation='cut-accept2')
        self.assertEqual('deprecated',self.entry()['record']['state'])
        comments=[c['text'] for row in self.native.rows for c in row.get('comments',[]) if c.get('text','').startswith(ir.ACCEPTANCE_PREFIX)]
        self.assertEqual(len(comments),len(set(comments)))

    def test_unknown_versions_and_corrupt_graph_make_retirement_incomplete(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='retirement-incomplete',revision=3,
                           expected_sha256=record['sha256'],state='retired'))
        self.area.seed('malformed-capability',labels=['capability','capability-key:future'],status='closed',
                       comments=[{'id':'future','author':OPERATOR,'text':'Kind: capability-entry-v99\n{}'}])
        self.assertFalse(self.context().usage()[1]['complete'])
        writes=len(self.native.writes())
        with self.assertRaisesRegex(ValueError,'incomplete coverage'):self.accept(operation='unknown-capability-refusal')
        self.assertEqual(writes,len(self.native.writes()))

    def test_complete_transition_receipt_is_backed_up_validated_and_not_releasable(self):
        import admin
        self.apply(payload());self.accept()
        self.apply(payload(key='iface.quotes.v2',replaces='iface.quotes.v1',operation_id='backup-major2'))
        proposed=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        self.accept(proposed,operation='backup-accept2')
        path=next((self.path/'.interface-transitions').glob('*.json'))
        receipt=json.loads(path.read_text());self.assertEqual('complete',receipt['status'])
        admin.validate_coordination_files({'.interface-transitions/'+path.name:receipt})
        broken=copy.deepcopy(receipt);broken['record']['meaning']='tampered'
        with self.assertRaises(ValueError):admin.validate_coordination_files({'.interface-transitions/'+path.name:broken})
        with self.assertRaises(ValueError):ir.reconcile(self.path,'backup-accept2',OPERATOR,'do not discard','released',self.native,operators=[OPERATOR])

    def test_initial_new_major_requires_replaces_when_a_predecessor_exists(self):
        self.apply(payload());self.accept()
        self.apply(payload(key='iface.quotes.v2',operation_id='unbound-major2'))
        proposed=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        writes=len(self.native.writes())
        with self.assertRaisesRegex(ValueError,'preceding major'):self.accept(proposed,operation='refused-major2')
        self.assertEqual(writes,len(self.native.writes()))

    def test_provider_pin_requires_live_readable_accepted_revision(self):
        self.apply(payload())
        self.assertFalse(self.context().accepted_pin('iface.quotes.v1',1))
        self.accept()
        self.assertTrue(self.context().accepted_pin('iface.quotes.v1',2))
        self.assertFalse(self.context().accepted_pin('iface.quotes.v1',99))
        row=next(row for row in self.native.rows if 'interface' in row.get('labels',[]))
        row['comments'].append({'id':'corrupt','text':'Kind: interface-entry-v99\n{}','author':OPERATOR})
        self.assertFalse(self.context().accepted_pin('iface.quotes.v1',2))

    def test_area_limit_fails_before_any_area_read(self):
        import program_links
        from unittest.mock import patch
        calls=[]
        context=ir.ProgramContext('prog',lambda name:calls.append(name) or [],operators=[OPERATOR])
        entries=[{'key':'program.area.area'+str(n),'state':'accepted'} for n in range(ir.AREA_MAX+1)]
        with patch.object(rr.KIND,'catalog',return_value=(entries,False)),patch.object(context,'coverage_state',return_value='live'):
            context.prepare()
            self.assertEqual(([],False,ir.AREA_MAX+1),context.areas())
        self.assertEqual(['prog'],calls)

    def test_media_type_is_bounded_and_version_change_is_explicit(self):
        bad=payload();bad['schema']['media_type']='x'*101+'/json'
        with self.assertRaises(ValueError):ir.entry_record(bad,1,'draft')
        self.apply(payload());self.accept();record=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='bad-change',revision=3,
                           expected_sha256=record['sha256'],meaning='A changed contract',state='accepted'))
        writes=len(self.native.writes())
        with self.assertRaisesRegex(ValueError,'additive'):self.accept(operation='initial-again')
        self.assertEqual(writes,len(self.native.writes()))

    def test_capability_local_and_qualified_alias_cannot_conflict(self):
        links=[{'iface':'iface:iface.quotes.v1@2','role':'provides'},
               {'iface':'iface:prog/iface.quotes.v1@3','role':'consumes'}]
        writes=len(self.native.writes())
        with self.assertRaisesRegex(ValueError,'Duplicate or conflicting'):
            cr.apply_native(cap_entry(interfaces=links), 'author', self.native, self.path, operators=[OPERATOR])
        self.assertEqual(writes,len(self.native.writes()))
        # A foreign/raw historical record with the same semantic conflict is
        # unknown coverage, not a missing consumer or a trusted provider.
        from unittest.mock import patch
        bad=[{'iface':'iface:iface.quotes.v1@2','role':'provides'},
             {'iface':'iface:area/iface.quotes.v1@3','role':'consumes'}]
        self.area.actor=OPERATOR
        with patch.object(cr,'_pre_write',return_value=None):
            cr.apply_native(cap_entry(operation='draft',operation_id='foreign-conflict',interfaces=bad,
                acceptance_state='accepted',acceptance=acceptance()),OPERATOR,self.area,self.path.parent/'area',
                operator=True,operators=[OPERATOR])
        self.assertFalse(self.context().usage()[1]['complete'])

    def test_missing_owner_authority_cannot_prove_consumer_free_coverage(self):
        # A valid owner-backed admission cannot be classified from a host view
        # that loaded no current memberships/accounts. Keep the operator-backed
        # defining area visible so retirement must reach the completeness check.
        from unittest.mock import patch
        self.apply(payload());self.accept();record=self.entry()['record']
        self.native.actor=OPERATOR
        rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'other-owner-link',
            'key':'program.area.ownerarea','title':'Owner-backed area','statement':'Area: ownerarea\nState: in',
            'authority':{'type':'decision','id':'decision-42'},'owner':'person:example',
            'review_by':payload()['review_by'],'tags':[],'decisions':[],
            'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,self.native,self.path,
            operator=True,operators=[OPERATOR])
        original=rr.KIND.catalog
        def owner_projection(rows,operators):
            entries,incomplete=original(rows,operators)
            for entry in entries:
                if entry.get('key')=='program.area.ownerarea':entry['accepted_by']='usr_'+'b'*16
            return entries,incomplete
        with patch.object(rr.KIND,'catalog',side_effect=owner_projection):
            self.apply(payload(operation='revise',operation_id='retire-owner-unknown',revision=3,
                               expected_sha256=record['sha256'],state='retired'))
            writes=len(self.native.writes())
            with self.assertRaisesRegex(ValueError,'incomplete coverage'):
                self.accept(operation='owner-authority-unknown')
            self.assertEqual(writes,len(self.native.writes()))
            uid='usr_'+'b'*16
            visible_owner=ir.ProgramContext('prog',lambda name:self.projects.get(name),operators=[OPERATOR],
                memberships={'prog':{uid:'owner'}},users={uid:{'disabled':False}})
            with self.assertRaisesRegex(ValueError,'incomplete coverage'):
                self.accept(operation='owner-area-unavailable',ctx=visible_owner)
            # An authoritative current view proving that the old acceptor is no
            # longer an owner makes the accepted admission incomplete.
            inactive=ir.ProgramContext('prog',lambda name:self.projects.get(name),operators=[OPERATOR],
                memberships={'prog':{uid:'viewer'}},users={uid:{'disabled':False}})
            with self.assertRaisesRegex(ValueError,'incomplete'):
                self.accept(operation='former-owner-incomplete',ctx=inactive)

    def test_missing_area_owner_view_is_incomplete_until_current_roles_loaded(self):
        from unittest.mock import patch
        uid='usr_'+'c'*16;original=rr.KIND.catalog
        def owner_projection(rows,operators):
            entries,incomplete=original(rows,operators)
            for entry in entries:
                if entry.get('key')=='program.member-of':entry['accepted_by']=uid
            return entries,incomplete
        with patch.object(rr.KIND,'catalog',side_effect=owner_projection):
            self.assertFalse(self.context().usage()[1]['complete'])
            known=ir.ProgramContext('prog',lambda name:self.projects.get(name),operators=[OPERATOR],
                memberships={'area':{uid:'owner'}},users={uid:{'disabled':False}})
            self.assertTrue(known.usage()[1]['complete'])
            self.assertEqual(['area'],known.areas()[0])

    def test_owner_takeover_cannot_replace_first_or_pending_accepted_draft(self):
        other=RefNative();self.projects['other']=other.rows
        for native,path,key,text in [(self.native,self.path,'program.area.other','Area: other\nState: in'),
            (other,self.path.parent/'other','program.member-of','Program: prog\nState: in')]:
            path.mkdir(exist_ok=True);native.seed('decision-42',issue_type='decision');native.actor=OPERATOR
            rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'takeover-link-'+key,
                'key':key,'title':'Other link','statement':text,'authority':{'type':'decision','id':'decision-42'},
                'owner':'person:example','review_by':payload()['review_by'],'tags':[],'decisions':[],
                'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,native,path,operator=True,operators=[OPERATOR])
        self.assertIn('other',self.context().areas()[0])
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                if not accepted:self.apply(payload())
                else:self.accept()
                current=self.entry()['record'] if accepted else self.entry()['proposed']
                if accepted:
                    self.apply(payload(operation='revise',operation_id='pending-owner',revision=3,
                        expected_sha256=current['sha256'],compatibility={'rule':'additive-within-major','change':'additive'}))
                    current=self.entry()['proposed']
                before=copy.deepcopy(self.native.rows)
                with self.assertRaisesRegex(ValueError,'defining area'):
                    self.apply(payload(operation='revise',operation_id='takeover-'+str(accepted),
                        revision=current['revision']+1,expected_sha256=current['sha256'],owner_project='other'),
                        ctx=self.context(lambda area:area=='other'))
                self.assertEqual(before,self.native.rows)

    def test_accept_rechecks_stored_person_proposer_demotion_and_disabled_account(self):
        uid='usr_'+'d'*16
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'area':{uid:'coordinator'}}}
        ctx=self.context();ctx.authority_state=state
        self.apply(payload(),actor=uid,ctx=ctx)
        for role,disabled in [('contributor',False),('coordinator',True)]:
            state['memberships']['area'][uid]=role;state['users'][uid]['disabled']=disabled
            with self.subTest(role=role,disabled=disabled),self.assertRaisesRegex(ValueError,'proposer no longer coordinates'):
                self.accept(operation='live-person-'+role+str(disabled),ctx=ctx)
        state['users'][uid]['disabled']=False;state['memberships']['area'][uid]='coordinator'
        self.accept(operation='live-person-restored',ctx=ctx)
        state['memberships']['area'][uid]='contributor'
        with self.assertRaisesRegex(ValueError,'proposer no longer coordinates'):
            self.accept(p=ir.KIND.existing_revisions(ir.KIND.live_row(next(r for r in self.native.rows if r.get('id')==self.entry()['native_id']),[OPERATOR])[0])[1],operation='live-person-restored',ctx=ctx)

    def test_accept_rechecks_stored_agent_grant_and_live_issuer(self):
        uid='usr_'+'d'*16;aid='agent_'+'e'*16
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'area':{uid:'owner'}},
            'agents':{aid:{'id':aid,'owner':uid,'enabled':True,'projects':['area']}},
            'coordinator_grants':{'area':{aid:{'granted_by':uid,'granted_at':'2026-01-01T00:00:00Z'}}}}
        ctx=self.context();ctx.authority_state=state
        self.apply(payload(),actor=aid,ctx=ctx)
        grant=state['coordinator_grants']['area'].pop(aid)
        with self.assertRaisesRegex(ValueError,'proposer no longer coordinates'):self.accept(operation='revoked-agent',ctx=ctx)
        state['coordinator_grants']['area'][aid]=grant;state['memberships']['area'][uid]='coordinator'
        with self.assertRaisesRegex(ValueError,'proposer no longer coordinates'):self.accept(operation='demoted-issuer',ctx=ctx)
        state['memberships']['area'][uid]='owner';self.accept(operation='restored-agent',ctx=ctx)

    def test_program_project_consumer_blocks_retirement(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        cap=cap_entry(operation='draft',operation_id='program-consumer',interfaces=[{'iface':'iface:iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        self.native.actor=OPERATOR
        cr.apply_native(cap,OPERATOR,self.native,self.path,operator=True,operators=[OPERATOR])
        self.apply(payload(operation='revise',operation_id='retire-local-consumer',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        with self.assertRaisesRegex(ValueError,'known current consumers'):self.accept(operation='local-consumer-refusal')

    def test_retirement_owner_loss_or_disabled_accepted_link_is_incomplete(self):
        from unittest.mock import patch
        self.apply(payload());self.accept();record=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='retire-failed-live-side',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        # Keep the defining area linked; a second admitted side loses its live owner.
        self.native.actor=OPERATOR
        rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'unreadable-admitted-side',
            'key':'program.area.other','title':'Other','statement':'Area: other\nState: in',
            'authority':{'type':'decision','id':'decision-42'},'owner':'person:example',
            'review_by':payload()['review_by'],'tags':[],'decisions':[],
            'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,self.native,self.path,operator=True,operators=[OPERATOR])
        uid='usr_'+'b'*16;original=rr.KIND.catalog
        def projected(rows,operators):
            entries,inc=original(rows,operators)
            for e in entries:
                if e.get('key')=='program.area.other':e['accepted_by']=uid
            return entries,inc
        with patch.object(rr.KIND,'catalog',side_effect=projected):
            for role,disabled in [('contributor',False),('owner',True)]:
                ctx=self.context();ctx.memberships={'prog':{uid:role}};ctx.users={uid:{'disabled':disabled}}
                with self.subTest(role=role,disabled=disabled),self.assertRaisesRegex(ValueError,'incomplete'):
                    self.accept(operation='failed-live-side-'+role,ctx=ctx)

    def test_v1_capability_rejects_v2_field_and_additive_stays_unverified(self):
        record=cr.entry_record(cap_entry(),1,'draft');record['interfaces']=[]
        record['sha256']=content_hash(record)
        with self.assertRaises(ValueError):cr.validate_entry(record)
        self.apply(payload());self.accept();old=self.entry()['record']
        self.apply(payload(operation='revise',operation_id='additive-unverified',revision=3,
            expected_sha256=old['sha256'],compatibility={'rule':'additive-within-major','change':'additive'}))
        self.accept(operation='accept-additive-unverified')
        self.assertEqual('compatibility-unverified',self.entry()['compatibility'])
        self.assertIn('compatibility-unverified',ir.flags(self.entry()['record'],[],True))

    def test_unreadable_area_does_not_assert_provider_absence_flags(self):
        record=ir.entry_record(payload(),2,'accepted')
        consumer={'role':'consumes','key':record['key'],'minimum':2}
        self.assertIn('provider-behind',ir.flags(record,[consumer],True))
        self.assertNotIn('provider-behind',ir.flags(record,[consumer],False))
        self.apply(payload());self.accept();self.projects['area']=None
        self.assertFalse(self.context().usage()[1]['complete'])

    def test_provider_pin_without_live_accepted_revision_does_not_count(self):
        self.apply(payload());self.accept()
        self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='unaccepted-provider-pin',interfaces=[{'iface':'iface:prog/iface.quotes.v1@99','role':'provides'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        links,coverage=self.context().usage();self.assertTrue(coverage['complete']);self.assertEqual([],links)


    def test_operator_reconcile_completes_pending_second_leg_of_completed_accept(self):
        from unittest.mock import patch
        self.apply(payload());self.accept()
        self.apply(payload(key='iface.quotes.v2',replaces='iface.quotes.v1',operation_id='recover-major2'))
        proposed=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        original=self.native.__class__.__call__
        def cut(native,args):
            if args[:2]==['comments','add'] and len(args)>3 and args[3].startswith(ir.ENTRY_PREFIX):
                record=ir.parse_entry(args[3])
                if record and record['state']=='deprecated':raise RuntimeError('cut before predecessor revision')
            return original(native,args)
        with patch.object(self.native.__class__,'__call__',cut):
            with self.assertRaisesRegex(RuntimeError,'cut before'):self.accept(proposed,operation='recover-accept2')
        self.native.actor=OPERATOR
        with ir.context(self.context()):
            result=ir.reconcile(self.path,'recover-accept2',OPERATOR,'finish state-only leg','complete',self.native,operators=[OPERATOR])
        self.assertTrue(result['transition_complete']);self.assertEqual('deprecated',self.entry()['record']['state'])
        count=len(self.native.writes())
        with ir.context(self.context()):
            ir.reconcile(self.path,'recover-accept2',OPERATOR,'finish state-only leg','complete',self.native,operators=[OPERATOR])
        self.assertEqual(count,len(self.native.writes()))

    def test_retirement_member_of_owner_demotion_or_disabled_acceptor_is_incomplete(self):
        from unittest.mock import patch
        self.apply(payload());self.accept();record=self.entry()['record']
        other=RefNative();self.projects['other']=other.rows
        for native,path,key,text in [(self.native,self.path,'program.area.other','Area: other\nState: in'),
            (other,self.path.parent/'other','program.member-of','Program: prog\nState: in')]:
            path.mkdir(exist_ok=True);native.seed('decision-42',issue_type='decision');native.actor=OPERATOR
            rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'accepted-side-'+key,
                'key':key,'title':'Other link','statement':text,'authority':{'type':'decision','id':'decision-42'},
                'owner':'person:example','review_by':payload()['review_by'],'tags':[],'decisions':[],
                'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,native,path,operator=True,operators=[OPERATOR])
        self.apply(payload(operation='revise',operation_id='retire-failed-member-of',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        uid='usr_'+'b'*16;original=rr.KIND.catalog
        def projected(rows,operators):
            entries,inc=original(rows,operators)
            if rows is other.rows:
                for e in entries:
                    if e.get('key')=='program.member-of':e['accepted_by']=uid
            return entries,inc
        with patch.object(rr.KIND,'catalog',side_effect=projected):
            for role,disabled in [('contributor',False),('owner',True)]:
                ctx=self.context();ctx.memberships={'other':{uid:role}};ctx.users={uid:{'disabled':disabled}}
                with self.subTest(role=role,disabled=disabled),self.assertRaisesRegex(ValueError,'incomplete'):
                    self.accept(operation='failed-member-of-'+role,ctx=ctx)

    def test_only_stored_defining_area_coordinator_can_revise_same_owner(self):
        self.apply(payload());draft=self.entry()['proposed']
        with self.assertRaisesRegex(ValueError,'coordination'):
            self.apply(payload(operation='revise',operation_id='same-owner-wrong-coordinator',revision=2,
                expected_sha256=draft['sha256']),ctx=self.context(lambda area:False))
        self.assertEqual(draft,self.entry()['proposed'])

    def test_capability_mutex_selection_includes_implicit_withdrawals_and_pinned_accept(self):
        native=RefNative();native.actor=OPERATOR
        path=self.path.parent/'caps';path.mkdir()
        plain=cap_entry()
        self.assertFalse(cr.touches_interfaces(plain,native,[OPERATOR]))
        v2=cap_entry(operation='draft',operation_id='cap-mutex-v2',interfaces=[],acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(v2,OPERATOR,native,path,operator=True,operators=[OPERATOR])
        self.assertTrue(cr.touches_interfaces(dict(plain,operation='revise'),native,[OPERATOR]))
        self.assertTrue(cr.touches_interfaces(dict(plain,operation='accept'),native,[OPERATOR]))
        self.assertTrue(cr.touches_interfaces(dict(plain,operation='retire'),native,[OPERATOR]))

    def test_legacy_stored_draft_owner_disagreement_cannot_be_accepted(self):
        made=self.apply(payload());draft=self.entry()['proposed']
        changed=copy.deepcopy(draft);changed.update(revision=2,owner_project='other')
        changed['sha256']=content_hash(changed)
        # Simulate a pre-fix owner takeover already present in native history.
        self.native.actor=OPERATOR
        self.native(['comments','add',made['native_id'],ir.KIND.entry_comment(changed),'--json'])
        with self.assertRaisesRegex(ValueError,'Stored interface revisions disagree'):
            self.accept(changed,operation='legacy-takeover-refused')
        self.assertIsNone(self.entry()['record'])


    def test_malformed_batch_mutex_preflight_leaves_validation_to_writer_without_reads(self):
        def forbidden(args):raise AssertionError('malformed batch performed a native read')
        for items in (None,'bad',[None],['bad'],[1]):
            with self.subTest(items=items):
                self.assertTrue(cr.touches_interfaces({'items':items},forbidden,[OPERATOR]))

    def test_removed_operator_consumer_acceptance_makes_retirement_incomplete(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        self.area.actor='ops2'
        cap=cap_entry(operation='draft',operation_id='ops2-consumer',interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,'ops2',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,'ops2'])
        before=self.context();before.operators=[OPERATOR,'ops2']
        self.assertTrue(before.usage()[1]['complete']);self.assertEqual(1,len(before.usage()[0]))
        self.apply(payload(operation='revise',operation_id='retire-inert-cap',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        self.assertFalse(self.context().usage()[1]['complete'])
        with self.assertRaisesRegex(ValueError,'incomplete'):self.accept(operation='refuse-inert-cap')

    def test_removed_operator_bilateral_link_acceptances_make_retirement_incomplete(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        other=RefNative();self.projects['other']=other.rows
        for native,path,key,text in [(self.native,self.path,'program.area.other','Area: other\nState: in'),
            (other,self.path.parent/'other','program.member-of','Program: prog\nState: in')]:
            path.mkdir(exist_ok=True);native.seed('decision-42',issue_type='decision');native.actor='ops2'
            rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'ops2-side-'+key,
                'key':key,'title':'Other link','statement':text,'authority':{'type':'decision','id':'decision-42'},
                'owner':'person:example','review_by':payload()['review_by'],'tags':[],'decisions':[],
                'acceptance_state':'accepted','acceptance':acceptance()},'ops2',native,path,operator=True,operators=[OPERATOR,'ops2'])
        before=self.context();before.operators=[OPERATOR,'ops2'];self.assertIn('other',before.areas()[0])
        self.apply(payload(operation='revise',operation_id='retire-inert-sides',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        self.assertFalse(self.context().usage()[1]['complete'])
        with self.assertRaisesRegex(ValueError,'incomplete'):self.accept(operation='refuse-inert-sides')

    def test_replaces_another_area_is_refused_independently_of_entry_owner_changes(self):
        self.apply(payload());self.accept()
        other=RefNative();self.projects['other']=other.rows
        for native,path,key,text in [(self.native,self.path,'program.area.other','Area: other\nState: in'),
            (other,self.path.parent/'other','program.member-of','Program: prog\nState: in')]:
            path.mkdir(exist_ok=True);native.seed('decision-42',issue_type='decision');native.actor=OPERATOR
            rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'replace-other-'+key,
                'key':key,'title':'Other link','statement':text,'authority':{'type':'decision','id':'decision-42'},
                'owner':'person:example','review_by':payload()['review_by'],'tags':[],'decisions':[],
                'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,native,path,operator=True,operators=[OPERATOR])
        self.apply(payload(key='iface.quotes.v2',owner_project='other',replaces='iface.quotes.v1',operation_id='other-major'))
        new=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        before=copy.deepcopy(self.native.rows)
        with self.assertRaises(ValueError):self.accept(new,operation='reject-other-predecessor')
        self.assertEqual(before,self.native.rows,'replaces from another area must refuse before committing the new major')

    @unittest.skipIf(__import__('os').name=='nt','endpoint is POSIX-only')
    def test_endpoint_flags_use_caller_read_gate_and_never_read_hidden_area_counting_backend(self):
        import endpoint
        from unittest.mock import patch
        from types import SimpleNamespace
        self.apply(payload());self.accept()
        self.native.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='counted-program-consumer',interfaces=[{'iface':'iface:iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,OPERATOR,self.native,self.path,operator=True,operators=[OPERATOR])
        root=self.path.parent
        for project in ('prog','area'):
            (root/project/'.beads').mkdir(exist_ok=True)
            (root/project/'.beads/metadata.json').write_text('{}')
        (root/'deployment.private.json').write_text(json.dumps({'password':'synthetic','unit':'none','operators':[OPERATOR]}))
        calls=[]
        def argv(root,path,actor,args,**kwargs):return [Path(path).name,*args]
        def run(command,env,**kwargs):
            project,*args=command;calls.append(project)
            rows=self.projects[project]
            if args==['export','--all']:stdout='\n'.join(json.dumps(row) for row in rows)+'\n'
            else:stdout=(self.native if project=='prog' else self.area)(args)
            return SimpleNamespace(returncode=0,stdout=stdout,stderr='')
        request={'project':'prog','actor':OPERATOR,'action':'interface','args':['list']}
        with patch.object(endpoint,'project_dir',side_effect=lambda root,name:root/name), \
             patch.object(endpoint,'environment',return_value={}), \
             patch.object(endpoint.native,'argv',side_effect=argv),patch.object(endpoint.native,'run',side_effect=run):
            hidden=json.loads(endpoint.execute(root,request,key_projects={'prog'})['stdout'])
            self.assertFalse(hidden['program_coverage']['complete']);self.assertNotIn('area',calls)
            self.assertNotIn('no-provider',hidden['items'][0]['flags'])
            self.assertNotIn('provider-behind',hidden['items'][0]['flags'])
            self.assertNotIn('orphan',hidden['items'][0]['flags'])
            calls.clear()
            visible=json.loads(endpoint.execute(root,request,key_projects={'prog','area'})['stdout'])
            self.assertTrue(visible['program_coverage']['complete']);self.assertEqual(1,calls.count('area'))
            self.assertIn('no-provider',visible['items'][0]['flags'])

    @unittest.skipIf(__import__('os').name=='nt','endpoint is POSIX-only')
    def test_the_program_view_section_gates_areas_like_the_interface_read(self):
        # kittrial-5bb.467: the same ProgramContext, the readable set is the only gate on an area.
        import endpoint
        import program_isolation
        self.apply(payload());self.accept()
        self.area.actor=OPERATOR
        cap=cap_entry(operation='draft',operation_id='view-consumer',interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(cap,OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        calls=[]
        def read(other):
            calls.append(other);return self.projects.get(other)
        def section(readable,rows=None):
            del calls[:]
            return endpoint.interface_section('prog',[OPERATOR],readable,{},read,self.native.rows if rows is None else rows,0)
        whole=section({'prog','area'})
        self.assertEqual(('ok',True,1),(whole['state'],whole['complete'],whole['total']))
        row=whole['items'][0]
        self.assertEqual(('iface.quotes.v1','accepted',2),(row['key'],row['lifecycle'],row['revision']))
        self.assertEqual([{'area':'area','minimum':2}],row['consumers'])
        self.assertIn('no-provider',row['flags'])
        cut=section({'prog'})
        self.assertNotIn('area',calls)                       # an area outside the readable set is never read
        self.assertFalse(cut['complete'])
        self.assertEqual([],cut['items'][0]['consumers'])
        for flag in ('orphan','no-provider','provider-behind'):
            self.assertNotIn(flag,cut['items'][0]['flags'])
        program_isolation.assert_interfaces_section_hidden(self,cut,{'area'},'unreadable')
        self.assertNotIn('"area": "area"',json.dumps(cut))
        # An unreadable area and a missing one give the same section.
        self.projects['area']=None
        self.assertEqual(cut,section({'prog','area'}))
        # No gate at all: an operator's unbound key reads every area.
        self.projects['area']=self.area.rows
        self.assertEqual(whole,section(None))

    @unittest.skipIf(__import__('os').name=='nt','endpoint is POSIX-only')
    def test_the_program_view_section_shows_a_draft_and_nothing_for_an_unreadable_entry(self):
        import endpoint
        self.apply(payload(state='draft'))
        read=lambda other:self.projects.get(other)
        shown=endpoint.interface_section('prog',[OPERATOR],{'prog','area'},{},read,self.native.rows,0)
        self.assertEqual([('iface.quotes.v1','draft',['compatibility-unverified'])],
                         [(row['key'],row['lifecycle'],row['flags']) for row in shown['items']])

    def test_frozen_graph_rechecks_cached_read_gate_without_backend_io_under_authority(self):
        self.apply(payload());self.accept();record=self.entry()['record'];calls=[];authority=[False]
        def read(project):
            self.assertFalse(authority[0],'a graph read acquired an area under authority')
            calls.append(project);return copy.deepcopy(self.projects.get(project))
        ctx=ir.ProgramContext('prog',read,operators=[OPERATOR],may_read=lambda project:True).prepare()
        self.assertEqual(['prog','area'],calls)
        authority[0]=True;ctx.accept(record)
        ctx.may_read=lambda project:project!='area'
        self.assertFalse(ctx.usage()[1]['complete']);self.assertEqual(['prog','area'],calls)
        self.assertIsNone(ctx.rows('newly-readable-area'));self.assertEqual(['prog','area'],calls)

    def test_explicit_operator_deprecation_recovery_after_original_proposer_demotion(self):
        from unittest.mock import patch
        uid='usr_'+'d'*16
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'area':{uid:'coordinator'}}}
        ctx=self.context();ctx.set_authority(state)
        self.apply(payload(),actor=uid,ctx=ctx);self.accept(ctx=ctx)
        self.apply(payload(key='iface.quotes.v2',replaces='iface.quotes.v1',operation_id='demoted-recovery-major'),actor=uid,ctx=ctx)
        proposed=ir.get(self.native.rows,'iface.quotes.v2',[OPERATOR])['proposed']
        original=self.native.__class__.__call__
        def cut(native,args):
            if args[:2]==['comments','add'] and len(args)>3 and args[3].startswith(ir.ENTRY_PREFIX):
                record=ir.parse_entry(args[3])
                if record and record['state']=='deprecated':raise RuntimeError('deprecation cut')
            return original(native,args)
        with patch.object(self.native.__class__,'__call__',cut):
            with self.assertRaisesRegex(RuntimeError,'deprecation cut'):self.accept(proposed,operation='demoted-recovery-accept',ctx=ctx)
        state['memberships']['area'][uid]='contributor';ctx.set_authority(state)
        with self.assertRaisesRegex(ValueError,'proposer no longer coordinates'):
            self.accept(proposed,operation='demoted-recovery-accept',ctx=ctx)
        before=self.entry()['record'];self.native.actor=OPERATOR
        denied=self.context();denied.operators=[]
        rows=copy.deepcopy(self.native.rows)
        with ir.context(denied),self.assertRaisesRegex(ValueError,'currently configured operator'):
            ir.reconcile(self.path,'demoted-recovery-accept',OPERATOR,'refused stale operator','complete',self.native,operators=[OPERATOR])
        self.assertEqual(rows,self.native.rows)
        for boundary,message in [('owner','Stored defining area'),('link','currently linked defining area')]:
            denied=self.context()
            target='stored_owner' if boundary=='owner' else 'areas'
            replacement=(lambda key:'changed-area') if boundary=='owner' else (lambda:([],True,0))
            with self.subTest(boundary=boundary),patch.object(denied,target,side_effect=replacement),ir.context(denied):
                with self.assertRaisesRegex(ValueError,message):
                    ir.reconcile(self.path,'demoted-recovery-accept',OPERATOR,'refuse changed graph','complete',self.native,operators=[OPERATOR])
            self.assertEqual(rows,self.native.rows)
        with ir.context(ctx):
            result=ir.reconcile(self.path,'demoted-recovery-accept',OPERATOR,'explicit program recovery','complete',self.native,operators=[OPERATOR])
        self.assertTrue(result['transition_complete']);after=self.entry()['record']
        self.assertEqual('deprecated',after['state'])
        for field in ir.CONTENT_FIELDS:
            if field!='state':self.assertEqual(before[field],after[field],field)
        self.assertTrue(any('explicit program recovery' in c.get('text','') for row in self.native.rows for c in row.get('comments',[])))
        writes=len(self.native.writes())
        with ir.context(ctx):ir.reconcile(self.path,'demoted-recovery-accept',OPERATOR,'explicit program recovery','complete',self.native,operators=[OPERATOR])
        self.assertEqual(writes,len(self.native.writes()))

    def test_withdrawal_requires_live_approval_after_operator_removal_and_can_be_reaffirmed(self):
        self.apply(payload());self.accept();record=self.entry()['record'];self.area.actor='ops2'
        initial=cap_entry(operation='draft',operation_id='withdrawable-op2-consumer',interfaces=[{'iface':'iface:prog/iface.quotes.v1@2','role':'consumes'}],
            acceptance_state='accepted',acceptance=acceptance())
        cr.apply_native(initial,'ops2',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,'ops2'])
        current=cr.KIND.find_entry(self.area.rows,initial['key'],[OPERATOR,'ops2'])['record']
        cr.apply_native(cap_entry(operation='revise',operation_id='withdraw-op2',revision=2,expected_sha256=current['sha256'],interfaces=[]),
            'ops2',self.area,self.path.parent/'area',operators=[OPERATOR,'ops2'])
        draft=cr.KIND.find_entry(self.area.rows,initial['key'],[OPERATOR,'ops2'])['proposed']
        cr.apply_native({'schema_version':1,'operation':'accept','operation_id':'accept-withdraw-op2','key':initial['key'],
            'revision':draft['revision'],'record_sha256':draft['sha256'],'acceptance_state':'accepted','acceptance':acceptance()},
            'ops2',self.area,self.path.parent/'area',operator=True,operators=[OPERATOR,'ops2'])
        before=self.context();before.operators=[OPERATOR,'ops2']
        self.assertTrue(before.usage()[1]['complete']);self.assertEqual([],before.usage()[0])
        self.assertFalse(self.context().usage()[1]['complete'],'an inert withdrawal cannot hide a formerly accepted consumer')
        withdrawn=cr.KIND.find_entry(self.area.rows,initial['key'],[OPERATOR,'ops2'])['record']
        self.area.actor=OPERATOR
        cr.apply_native({'schema_version':1,'operation':'accept','operation_id':'reaffirm-withdrawal','key':initial['key'],
            'revision':withdrawn['revision'],'record_sha256':withdrawn['sha256'],'acceptance_state':'accepted','acceptance':acceptance()},
            OPERATOR,self.area,self.path.parent/'area',operator=True,operators=[OPERATOR])
        self.assertTrue(self.context().usage()[1]['complete']);self.assertEqual([],self.context().usage()[0])
        self.apply(payload(operation='revise',operation_id='retire-after-real-withdrawal',revision=3,
            expected_sha256=record['sha256'],state='retired'));self.accept(operation='real-withdrawal-retire')
        self.assertEqual('retired',self.entry()['lifecycle'])

    def test_draft_snapshot_reads_only_defining_pair_but_retirement_inventories_all_areas(self):
        self.apply(payload());self.accept();record=self.entry()['record']
        other=RefNative();self.projects['other']=other.rows
        for native,path,key,text in [(self.native,self.path,'program.area.other','Area: other\nState: in'),
            (other,self.path.parent/'other','program.member-of','Program: prog\nState: in')]:
            path.mkdir(exist_ok=True);native.seed('decision-42',issue_type='decision');native.actor=OPERATOR
            rr.apply_native({'schema_version':1,'operation':'draft','operation_id':'snapshot-scope-'+key,
                'key':key,'title':'Other link','statement':text,'authority':{'type':'decision','id':'decision-42'},
                'owner':'person:example','review_by':payload()['review_by'],'tags':[],'decisions':[],
                'acceptance_state':'accepted','acceptance':acceptance()},OPERATOR,native,path,operator=True,operators=[OPERATOR])
        calls=[]
        def read(project):calls.append(project);return copy.deepcopy(self.projects.get(project))
        draft=payload(key='iface.new.v1',operation_id='new-snapshot')
        ctx=ir.ProgramContext('prog',read,operators=[OPERATOR]).prepare(draft)
        ctx.propose(draft);self.assertEqual(['prog','area'],calls)
        self.apply(payload(operation='revise',operation_id='snapshot-retirement',revision=3,
            expected_sha256=record['sha256'],state='retired'))
        calls.clear();target=self.entry()['proposed']
        ctx=ir.ProgramContext('prog',read,operators=[OPERATOR]).prepare({'operation':'accept','key':target['key'],'revision':target['revision']})
        ctx.accept(target);self.assertEqual(['prog','area','other'],calls)

    @unittest.skipIf(__import__('os').name=='nt','endpoint is POSIX-only')
    def test_endpoint_prepares_foreign_snapshots_before_authority_and_does_no_project_io_in_effect(self):
        self._endpoint_snapshot_probe()

    @unittest.skipIf(__import__('os').name=='nt','endpoint is POSIX-only')
    def test_endpoint_refreshes_authority_after_snapshots_before_effect(self):
        self._endpoint_snapshot_probe(revoke=True)

    def _endpoint_snapshot_probe(self,revoke=False):
        import endpoint,http_authority,contextlib
        from unittest.mock import patch
        from types import SimpleNamespace
        root=self.path.parent;uid='usr_'+'d'*16;inside=[False];exports=[]
        for project in ('prog','area'):
            (root/project/'.beads').mkdir(exist_ok=True);(root/project/'.beads/metadata.json').write_text('{}')
        state={'users':{uid:{'id':uid,'disabled':False}},'memberships':{'prog':{uid:'coordinator'},'area':{uid:'coordinator'}}}
        current=[state]
        before=copy.deepcopy(self.native.rows)
        config=SimpleNamespace(store=str(root/'state.json'),lock=str(root/'state.json.lock'))
        body=payload()
        for field in ('operation',):body.pop(field)
        request={'project':'prog','actor':uid,'action':'interface','args':['propose','@attachment:p'],
            'attachments':{'p':{'flag':'--file','text':json.dumps(body)}},'authority':{'via':'session','user_id':uid}}
        original_lock=endpoint.held_coordination_lock
        @contextlib.contextmanager
        def project_lock(path,shared=False):
            self.assertFalse(inside[0],'project lock acquired under authority')
            with original_lock(path,shared=shared):yield
        def argv(root,path,actor,args,**kwargs):return [Path(path).name,actor,*args]
        def run(command,env,**kwargs):
            project,actor,*args=command;native=self.native if project=='prog' else self.area;native.actor=actor
            if args[:1]==['export']:
                self.assertFalse(inside[0],'project snapshot read under authority');exports.append(project)
            return SimpleNamespace(returncode=0,stdout=native(args),stderr='')
        def guarded(root,req,journal,fn,**kwargs):
            inside[0]=True
            try:
                kwargs['identity_check']()
                if revoke:
                    current[0]=copy.deepcopy(state)
                    current[0]['memberships']['area'][uid]='contributor'
                return fn()
            finally:inside[0]=False
        with contextlib.ExitStack() as stack:
            for name in ('http_actor_denial','descriptor_actor_denial','block_mismatch_denial'):
                stack.enter_context(patch.object(endpoint,name,return_value=None))
            stack.enter_context(patch.object(endpoint,'verified_web_authority',return_value=True))
            stack.enter_context(patch.object(endpoint,'configured_coordinator_rules',return_value={}))
            stack.enter_context(patch.object(endpoint,'configured_operators',return_value=[OPERATOR]))
            stack.enter_context(patch.object(endpoint,'project_dir',side_effect=lambda root,name:root/name))
            stack.enter_context(patch.object(endpoint,'environment',return_value={}))
            stack.enter_context(patch.object(endpoint,'held_coordination_lock',side_effect=project_lock))
            stack.enter_context(patch.object(endpoint,'guarded_write',side_effect=guarded))
            stack.enter_context(patch.object(http_authority,'read_state',side_effect=lambda *a:current[0]))
            stack.enter_context(patch.object(http_authority,'decide',return_value={}))
            stack.enter_context(patch.object(endpoint.native,'argv',side_effect=argv))
            stack.enter_context(patch.object(endpoint.native,'run',side_effect=run))
            result=endpoint.execute(root,request,authority_config=config,require_authority=True)
        if revoke:
            self.assertNotEqual(0,result['returncode'],result)
            self.assertIn('coordination',result['stderr'])
            self.assertEqual(before,self.native.rows)
        else:self.assertEqual(0,result['returncode'],result)
        self.assertEqual(['prog','area'],exports)


class HostOperatorInterfaceReviseTests(unittest.TestCase):
    """kittrial-pscp: configured host operator draft-only revise with attribution and stored authority checks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'prog'; self.path.mkdir()
        self.native = RefNative(); self.area = RefNative()
        self.projects = {'prog': self.native.rows, 'area': self.area.rows}
        for native, path, key, text in [(self.native, self.path, 'program.area.area', 'Area: area\nState: in'),
                                        (self.area, self.path.parent / 'area', 'program.member-of', 'Program: prog\nState: in')]:
            path.mkdir(exist_ok=True); native.seed('decision-42', issue_type='decision'); native.actor = OPERATOR
            rr.apply_native({'schema_version': 1, 'operation': 'draft', 'operation_id': 'link-' + key,
                             'key': key, 'title': 'Link', 'statement': text,
                             'authority': {'type': 'decision', 'id': 'decision-42'},
                             'owner': 'person:example',
                             'review_by': (datetime.date.today() + datetime.timedelta(days=90)).isoformat(),
                             'tags': [], 'decisions': [], 'acceptance_state': 'accepted', 'acceptance': acceptance()},
                            OPERATOR, native, path, operator=True, operators=[OPERATOR])
        self.native.calls.clear()

    def context(self, may=None):
        return ir.ProgramContext('prog', lambda name: copy.deepcopy(self.projects.get(name)),
                                 operators=[OPERATOR], may_propose=may)

    def entry(self):
        return ir.get(self.native.rows, 'iface.quotes.v1', [OPERATOR])

    def host_context(self, actor=OPERATOR, operators=None, state=None):
        ops = [OPERATOR] if operators is None else list(operators)
        st = state or {}
        return ir.ProgramContext('prog', lambda name: copy.deepcopy(self.projects.get(name)), operators=ops,
                                 authority_state=st, memberships=st.get('memberships'), users=st.get('users'),
                                 host_operator=actor)

    def apply_host(self, p, actor=OPERATOR, operators=None, ctx=None):
        ops = [OPERATOR] if operators is None else list(operators)
        self.native.actor = actor
        active_ctx = ctx or self.host_context(actor=actor, operators=ops)
        with ir.context(active_ctx):
            ir.validate_host_payload(p)
            return ir.apply_host(p, actor, self.native, self.path, operators=ops)

    def seed_accepted_v1(self):
        return self.apply_host(payload(operation='draft', operation_id='host-draft-v1',
                                       acceptance_state='accepted', acceptance=acceptance()))

    def test_host_revise_writes_attributed_draft_and_separate_accept_preserves_attribution_and_pins(self):
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        self.assertEqual(1, rev1['revision'])
        self.assertNotIn('attribution', rev1)

        rev2_payload = payload(
            operation='revise', operation_id='host-revise-2', revision=2,
            expected_sha256=rev1['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'additive'},
            meaning='Additive revision 2 written by operator')
        draft_result = self.apply_host(rev2_payload)
        expected_attr = 'written by host operator %s on behalf of area area' % OPERATOR
        self.assertEqual(2, draft_result['revision'])
        self.assertEqual('draft', draft_result['state'])
        self.assertEqual('draft', draft_result['lifecycle'])
        self.assertEqual(expected_attr, draft_result['attribution'])

        # Active accepted revision 1 stays visible while draft 2 is pending; draft cannot satisfy accepted pin.
        view = self.entry()
        self.assertEqual(1, view['record']['revision'])
        self.assertEqual(2, view['proposed']['revision'])
        self.assertEqual(OPERATOR, view['proposed_by'])
        self.assertEqual(expected_attr, view['proposed']['attribution'])
        self.assertEqual(expected_attr, view['proposed_attribution'])
        self.assertTrue(self.context().accepted_pin('iface.quotes.v1', 1))
        self.assertFalse(self.context().accepted_pin('iface.quotes.v1', 2))

        # Native revision comment in history literally contains the attribution text and operator author.
        row = next(r for r in self.native.rows if r['id'] == draft_result['native_id'])
        rev2_comments = [c for c in row['comments']
                         if (ir.parse_entry(c['text']) or {}).get('revision') == 2]
        self.assertEqual(1, len(rev2_comments))
        self.assertEqual(OPERATOR, rev2_comments[0]['author'])
        self.assertIn(expected_attr, rev2_comments[0]['text'])

        # Exact retry of host revise reconciles with zero new native writes.
        writes = len(self.native.writes())
        retry = self.apply_host(rev2_payload)
        self.assertTrue(retry['reconciled'])
        self.assertEqual(draft_result['record_comment_id'], retry['record_comment_id'])
        self.assertEqual(writes, len(self.native.writes()))

        # Separate F3 acceptance produces accepted revision 3 preserving attribution so acceptance is never
        # mistaken for the area's own proposal.
        accept_payload = {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'host-accept-2',
            'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': view['proposed']['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }
        accepted = self.apply_host(accept_payload)
        self.assertEqual(3, accepted['revision'])
        self.assertEqual('accepted', accepted['lifecycle'])
        self.assertEqual(expected_attr, accepted['attribution'])
        after = self.entry()
        self.assertEqual(3, after['record']['revision'])
        self.assertIsNone(after['proposed'])
        self.assertEqual(expected_attr, after['record']['attribution'])
        self.assertEqual(expected_attr, after['attribution'])
        self.assertTrue(self.context().accepted_pin('iface.quotes.v1', 3))
        self.assertTrue(self.context().usage()[1]['complete'])

        # Exact retry of accept is idempotent.
        writes = len(self.native.writes())
        self.apply_host(accept_payload)
        self.assertEqual(writes, len(self.native.writes()))

    def test_acceptance_refused_after_operator_removed_or_listed_operator_fails_stored_proposer_check(self):
        # Condition 3 part A: ordinary host operator removed from allowlist before acceptance.
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        rev2 = payload(
            operation='revise', operation_id='cond3a-rev2', revision=2,
            expected_sha256=rev1['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'additive'},
            meaning='Draft by ops1')
        self.apply_host(rev2, actor='ops1', operators=[OPERATOR, 'ops1'])
        draft = ir.get(self.native.rows, 'iface.quotes.v1', [OPERATOR, 'ops1'])['proposed']
        writes = len(self.native.writes())
        accept_p = {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'cond3a-accept',
            'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': draft['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }
        with self.assertRaisesRegex(ValueError, 'proposer no longer coordinates'):
            self.apply_host(accept_p, actor=OPERATOR, operators=[OPERATOR])
        self.assertEqual(writes, len(self.native.writes()))
        self.assertEqual(1, self.entry()['record']['revision'])

        # Condition 3 part B: HTTP-shaped actor ids are refused on host apply_host even if listed on the
        # operator allowlist and coordinating the area; when such an actor proposes a web draft (no attribution)
        # and is later demoted or disabled while still on the operator allowlist, host acceptance MUST refuse.
        uid = 'usr_' + 'e' * 16
        ops_with_uid = [OPERATOR, 'ops1', uid]
        coord_state = {'users': {uid: {'id': uid, 'disabled': False}}, 'memberships': {'area': {uid: 'coordinator'}}}
        writes = len(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'non-HTTP configured host operator'):
            self.apply_host(
                payload(operation='revise', operation_id='cond3b-host-http-refuse', revision=3,
                        expected_sha256=draft['sha256'],
                        compatibility={'rule': 'additive-within-major', 'change': 'additive'}),
                actor=uid, operators=ops_with_uid,
                ctx=self.host_context(actor=uid, operators=ops_with_uid, state=coord_state))
        self.assertEqual(writes, len(self.native.writes()))

        # uid proposes rev 3 via the web path (no host attribution) while coordinating 'area'.
        rev3_p = payload(
            operation='revise', operation_id='cond3b-rev3', revision=3,
            expected_sha256=draft['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'additive'},
            meaning='Web draft by listed HTTP-shaped coordinator')
        web_ctx = ir.ProgramContext(
            'prog', lambda name: copy.deepcopy(self.projects.get(name)),
            operators=ops_with_uid, authority_state=coord_state,
            memberships=coord_state['memberships'], users=coord_state['users'],
            may_propose=lambda area: area == 'area').prepare(rev3_p)
        self.native.actor = uid
        with ir.context(web_ctx):
            ir.apply_native(rev3_p, uid, self.native, self.path, operator=False, operators=ops_with_uid, web_service=True)
        draft3 = ir.get(self.native.rows, 'iface.quotes.v1', ops_with_uid)['proposed']
        self.assertNotIn('attribution', draft3)

        # Now demote uid in 'area' while KEEPING uid on the operator allowlist: acceptance MUST refuse!
        demoted_state = {'users': {uid: {'id': uid, 'disabled': False}}, 'memberships': {'area': {uid: 'contributor'}}}
        writes = len(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'proposer no longer coordinates'):
            self.apply_host(
                {'schema_version': 1, 'operation': 'accept', 'operation_id': 'cond3b-accept-demoted',
                 'key': 'iface.quotes.v1', 'revision': 3, 'record_sha256': draft3['sha256'],
                 'acceptance_state': 'accepted', 'acceptance': acceptance()},
                actor=OPERATOR, operators=ops_with_uid,
                ctx=self.host_context(actor=OPERATOR, operators=ops_with_uid, state=demoted_state))
        self.assertEqual(writes, len(self.native.writes()))
        self.assertEqual(1, ir.get(self.native.rows, 'iface.quotes.v1', ops_with_uid)['record']['revision'])

        # Also refused when uid is disabled while still on the allowlist.
        disabled_state = {'users': {uid: {'id': uid, 'disabled': True}}, 'memberships': {'area': {uid: 'coordinator'}}}
        with self.assertRaisesRegex(ValueError, 'proposer no longer coordinates'):
            self.apply_host(
                {'schema_version': 1, 'operation': 'accept', 'operation_id': 'cond3b-accept-disabled',
                 'key': 'iface.quotes.v1', 'revision': 3, 'record_sha256': draft3['sha256'],
                 'acceptance_state': 'accepted', 'acceptance': acceptance()},
                actor=OPERATOR, operators=ops_with_uid,
                ctx=self.host_context(actor=OPERATOR, operators=ops_with_uid, state=disabled_state))
        self.assertEqual(writes, len(self.native.writes()))

    def test_forged_attribution_mismatch_is_refused_at_acceptance(self):
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        forged = copy.deepcopy(rev1)
        forged.update(revision=2, acceptance_state='draft',
                      compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                      attribution='written by host operator other-op on behalf of area area')
        forged['sha256'] = content_hash(forged)
        row = next(r for r in self.native.rows if 'interface' in r.get('labels', []))
        self.native.actor = OPERATOR
        self.native(['comments', 'add', row['id'], ir.KIND.entry_comment(forged), '--json'])
        writes = len(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'attribution does not match'):
            self.apply_host(
                {'schema_version': 1, 'operation': 'accept', 'operation_id': 'reject-forged-attr',
                 'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': forged['sha256'],
                 'acceptance_state': 'accepted', 'acceptance': acceptance()})
        self.assertEqual(writes, len(self.native.writes()))

    def test_host_revise_refusals_missing_key_non_operator_closed_fields_area_swap_stale_hash_and_unlinked_area(self):
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        base = payload(
            operation='revise', operation_id='rev-valid', revision=2,
            expected_sha256=rev1['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'additive'})
        writes = len(self.native.writes())

        # Missing key refused.
        with self.assertRaisesRegex(ValueError, 'Unknown interface key'):
            self.apply_host(dict(base, key='iface.missing.v1', operation_id='rev-missing'))
        # Non-operator refused before write (both via apply_host and direct ProgramContext.propose).
        with self.assertRaisesRegex(ValueError, 'configured operator'):
            self.apply_host(dict(base, operation_id='rev-unlisted'), actor='outsider')
        with self.assertRaisesRegex(ValueError, 'eligible configured host operator'):
            self.host_context(actor='outsider', operators=[OPERATOR]).propose(base)
        with self.assertRaisesRegex(ValueError, 'eligible configured host operator'):
            self.host_context(actor='usr_' + '1' * 16, operators=[OPERATOR, 'usr_' + '1' * 16]).propose(base)
        # Payload with injected author, attribution, F3 acceptance fields, or labels refused.
        for bad in [
            dict(base, operation_id='rev-author', author=OPERATOR),
            dict(base, operation_id='rev-attr', attribution='written by host operator ops on behalf of area area'),
            dict(base, operation_id='rev-f3', acceptance_state='accepted', acceptance=acceptance()),
            dict(base, operation_id='rev-labels', labels=['interface:accepted']),
        ]:
            with self.subTest(bad=bad['operation_id']), self.assertRaises(ValueError):
                self.apply_host(bad)
        # Stored-area swap refused, and prepare() selects the stored defining area, not the swapped one.
        other = RefNative(); self.projects['other'] = other.rows
        for native, path, key, text in [(self.native, self.path, 'program.area.other', 'Area: other\nState: in'),
                                        (other, self.path.parent / 'other', 'program.member-of', 'Program: prog\nState: in')]:
            path.mkdir(exist_ok=True); native.seed('decision-42', issue_type='decision'); native.actor = OPERATOR
            rr.apply_native({'schema_version': 1, 'operation': 'draft', 'operation_id': 'swap-link-' + key,
                             'key': key, 'title': 'Link', 'statement': text,
                             'authority': {'type': 'decision', 'id': 'decision-42'},
                             'owner': 'person:example', 'review_by': payload()['review_by'], 'tags': [], 'decisions': [],
                             'acceptance_state': 'accepted', 'acceptance': acceptance()},
                            OPERATOR, native, path, operator=True, operators=[OPERATOR])
        calls = []
        swap_payload = dict(base, operation_id='rev-area-swap', owner_project='other')
        ctx = ir.ProgramContext('prog', lambda name: calls.append(name) or self.projects.get(name),
                                operators=[OPERATOR], host_operator=OPERATOR).prepare(swap_payload)
        self.assertEqual(['prog', 'area'], calls)
        writes = len(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'defining area'):
            self.apply_host(swap_payload, ctx=ctx)
        # Stale expected_sha256 refused.
        with self.assertRaisesRegex(ValueError, 'expected_sha256'):
            self.apply_host(dict(base, operation_id='rev-stale', expected_sha256='0' * 64))
        # Unlinked defining area refused.
        self.projects['area'] = None
        with self.assertRaisesRegex(ValueError, 'currently linked readable program member'):
            self.apply_host(dict(base, operation_id='rev-unlinked'))
        self.projects['area'] = self.area.rows
        self.assertEqual(writes, len(self.native.writes()))

    def test_host_draft_refusal_text_and_help_pin_without_altering_web_or_other_kinds(self):
        # Condition 1: help_payload()['writes'] names admin.py interface-apply draft, revise and accept.
        writes_help = ir.help_payload()['writes']
        self.assertIn('admin.py interface-apply', writes_help)
        self.assertIn('revise', writes_help)
        self.assertIn('draft', writes_help)
        self.assertIn('accept', writes_help)

        # Host interface draft with revision != 1 names admin.py interface-apply with operation "revise".
        with self.assertRaisesRegex(ValueError, r'admin\.py interface-apply with operation "revise"'):
            ir.validate_host_payload(payload(operation='draft', revision=2,
                                             acceptance_state='accepted', acceptance=acceptance()))
        # Host interface draft on existing key names admin.py interface-apply with operation "revise".
        self.seed_accepted_v1()
        with self.assertRaisesRegex(ValueError, r'admin\.py interface-apply with operation "revise"'):
            self.apply_host(payload(operation='draft', operation_id='dup-host-draft-1',
                                    acceptance_state='accepted', acceptance=acceptance()))
        # check_key_unique and check_revision directly for host interface draft also name it.
        row = next(r for r in self.native.rows if 'interface' in r.get('labels', []))
        with self.assertRaisesRegex(ValueError, r'admin\.py interface-apply with operation "revise"'):
            ir.KIND.check_key_unique([row], payload(operation='draft', operation_id='dup-preflight'), None)
        with self.assertRaisesRegex(ValueError, r'admin\.py interface-apply with operation "revise"'):
            ir.KIND.check_revision(payload(operation='draft', operation_id='dup-rev'), 2,
                                   ir.KIND.existing_revisions(row), {}, row['id'])

        # Ordinary web/SSH interface propose and other keyed kinds (reference, capability) stay unchanged.
        with self.assertRaisesRegex(ValueError, r'^propose creates revision 1; use revise for later revisions$'):
            ir.KIND.validate_payload(payload(operation='propose', revision=2), operator=False)
        self.assertEqual(('accept', 'draft'), ir.keyed_entries.OPERATOR_OPERATIONS)
        with self.assertRaisesRegex(ValueError, r'operation must be one of accept, draft'):
            rr.KIND.validate_payload({'operation': 'revise'}, operator=True)
        with self.assertRaisesRegex(ValueError, r'operation must be one of accept, draft, retire'):
            cr.KIND.validate_payload({'operation': 'revise'}, operator=True)
        with self.assertRaisesRegex(ValueError, r'^draft creates revision 1; use revise for later revisions$'):
            rr.KIND.validate_payload(
                {'schema_version': 1, 'operation': 'draft', 'operation_id': 'ref-draft-2', 'revision': 2,
                 'key': 'ref.example', 'title': 'T', 'statement': 'S',
                 'authority': {'type': 'repo-path', 'path': 'README.md', 'commit': '1' * 40, 'anchor': 'intro'},
                 'owner': 'person:example', 'review_by': payload()['review_by'], 'tags': [], 'decisions': [],
                 'acceptance_state': 'accepted', 'acceptance': acceptance()},
                operator=True)

    def test_host_revise_retirement_exercises_consumer_and_coverage_checks(self):
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        self.area.actor = OPERATOR
        cap = cap_entry(operation='draft', operation_id='host-retire-consumer',
                        interfaces=[{'iface': 'iface:prog/iface.quotes.v1@1', 'role': 'consumes'}],
                        acceptance_state='accepted', acceptance=acceptance())
        cr.apply_native(cap, OPERATOR, self.area, self.path.parent / 'area', operator=True, operators=[OPERATOR])
        self.apply_host(payload(operation='revise', operation_id='host-retire-draft', revision=2,
                                expected_sha256=rev1['sha256'], state='retired'))
        draft = self.entry()['proposed']
        self.assertEqual('written by host operator %s on behalf of area area' % OPERATOR, draft['attribution'])
        writes = len(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'current consumers'):
            self.apply_host({'schema_version': 1, 'operation': 'accept', 'operation_id': 'host-retire-blocked',
                             'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': draft['sha256'],
                             'acceptance_state': 'accepted', 'acceptance': acceptance()})
        self.assertEqual(writes, len(self.native.writes()))
        self.area.rows[:] = [r for r in self.area.rows if 'capability' not in r.get('labels', [])]
        self.apply_host({'schema_version': 1, 'operation': 'accept', 'operation_id': 'host-retire-ok',
                         'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': draft['sha256'],
                         'acceptance_state': 'accepted', 'acceptance': acceptance()})
        self.assertEqual('retired', self.entry()['lifecycle'])

    def test_host_attributed_draft_requires_eligible_listed_host_operator_not_web_coordinator(self):
        """kittrial-pscp r2 (host-attribution-standing MUST): a draft carrying host-operator attribution
        authored by a web coordinator (usr_*) is refused on both host and web accept even when that user
        coordinates the defining area (and even if listed in operators), while an ordinary web proposal
        without attribution is still accepted."""
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        uid = 'usr_' + 'b' * 16
        coord_state = {'users': {uid: {'id': uid, 'disabled': False}},
                       'memberships': {'area': {uid: 'coordinator'}, 'prog': {uid: 'coordinator'}}}
        planted = copy.deepcopy(rev1)
        planted.update(revision=2, acceptance_state='draft',
                       compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                       attribution='written by host operator %s on behalf of area area' % uid)
        planted['sha256'] = content_hash(planted)
        row = next(r for r in self.native.rows if 'interface' in r.get('labels', []))
        self.native.actor = uid
        self.native(['comments', 'add', row['id'], ir.KIND.entry_comment(planted), '--json'])
        accept_p = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'reject-web-host-attr',
                    'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': planted['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance()}
        for ops_list in ([OPERATOR], [OPERATOR, uid]):
            with self.subTest(ops=ops_list):
                writes = len(self.native.writes())
                with self.assertRaisesRegex(ValueError, 'eligible configured host operator'):
                    self.apply_host(dict(accept_p, operation_id='reject-host-' + str(len(ops_list))),
                                    actor=OPERATOR, operators=ops_list,
                                    ctx=self.host_context(actor=OPERATOR, operators=ops_list, state=coord_state))
                web_ctx = ir.ProgramContext(
                    'prog', lambda name: copy.deepcopy(self.projects.get(name)),
                    operators=ops_list, authority_state=coord_state,
                    memberships=coord_state['memberships'], users=coord_state['users']).prepare(accept_p)
                self.native.actor = uid
                with ir.context(web_ctx), self.assertRaisesRegex(ValueError, 'eligible configured host operator'):
                    ir.apply_native(dict(accept_p, operation_id='reject-web-' + str(len(ops_list))),
                                    uid, self.native, self.path, operator=True, operators=ops_list,
                                    web_coordinator=True)
                self.assertEqual(writes, len(self.native.writes()))
        # Ordinary web proposal without attribution (in a fresh key) is still accepted cleanly.
        self.native.actor = OPERATOR
        v1_other = payload(operation='draft', operation_id='ordinary-v1', key='iface.webok.v1',
                           acceptance_state='accepted', acceptance=acceptance())
        self.apply_host(v1_other)
        base_other = ir.get(self.native.rows, 'iface.webok.v1', [OPERATOR])['record']
        web_rev = payload(operation='revise', operation_id='ordinary-web-rev2', key='iface.webok.v1',
                          revision=2, expected_sha256=base_other['sha256'],
                          compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                          meaning='Ordinary web revision')
        web_ctx = ir.ProgramContext(
            'prog', lambda name: copy.deepcopy(self.projects.get(name)),
            operators=[OPERATOR], authority_state=coord_state,
            memberships=coord_state['memberships'], users=coord_state['users'],
            may_propose=lambda area: area == 'area').prepare(web_rev)
        self.native.actor = uid
        with ir.context(web_ctx):
            ir.apply_native(web_rev, uid, self.native, self.path, operator=False, operators=[OPERATOR], web_service=True)
        web_draft = ir.get(self.native.rows, 'iface.webok.v1', [OPERATOR])['proposed']
        self.assertNotIn('attribution', web_draft)
        acc_web = self.apply_host(
            {'schema_version': 1, 'operation': 'accept', 'operation_id': 'ordinary-web-accept',
             'key': 'iface.webok.v1', 'revision': 2, 'record_sha256': web_draft['sha256'],
             'acceptance_state': 'accepted', 'acceptance': acceptance()},
            actor=OPERATOR, operators=[OPERATOR],
            ctx=self.host_context(actor=OPERATOR, operators=[OPERATOR], state=coord_state))
        self.assertEqual((3, 'accepted'), (acc_web['revision'], acc_web['lifecycle']))

    def test_forged_draft_under_legit_revise_in_same_cycle_refuses_acceptance(self):
        """kittrial-pscp r2 (kills Opus O6): a forged host-attributed draft earlier in the active
        unaccepted cycle is still caught when a later legitimate host revise supersedes it as target_rev."""
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        forged = copy.deepcopy(rev1)
        forged.update(revision=2, acceptance_state='draft',
                      compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                      attribution='written by host operator other-op on behalf of area area')
        forged['sha256'] = content_hash(forged)
        row = next(r for r in self.native.rows if 'interface' in r.get('labels', []))
        self.native.actor = OPERATOR
        self.native(['comments', 'add', row['id'], ir.KIND.entry_comment(forged), '--json'])
        # Legitimate host revise at rev 3 sits on top of forged rev 2 in the same unaccepted cycle.
        self.apply_host(payload(operation='revise', operation_id='legit-over-forged-r3', revision=3,
                                expected_sha256=forged['sha256'],
                                compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                                meaning='Legitimate rev 3 on top of forged rev 2'))
        rev3 = self.entry()['proposed']
        self.assertEqual(3, rev3['revision'])
        writes = len(self.native.writes())
        with self.assertRaisesRegex(ValueError, 'attribution does not match'):
            self.apply_host({'schema_version': 1, 'operation': 'accept', 'operation_id': 'accept-over-forged',
                             'key': 'iface.quotes.v1', 'revision': 3, 'record_sha256': rev3['sha256'],
                             'acceptance_state': 'accepted', 'acceptance': acceptance()})
        self.assertEqual(writes, len(self.native.writes()))

    def test_one_way_attributed_record_fails_closed_on_pre_pscp_schema_check(self):
        """kittrial-pscp r2 (Opus S3): an attributed interface-entry-v1 record fails closed under the
        pre-pscp exact ENTRY_FIELDS equality check and cannot silently drop attribution without breaking sha256."""
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        self.apply_host(payload(operation='revise', operation_id='one-way-rev2', revision=2,
                                expected_sha256=rev1['sha256'],
                                compatibility={'rule': 'additive-within-major', 'change': 'additive'}))
        draft = self.entry()['proposed']
        self.assertIn('attribution', draft)
        self.assertNotEqual(set(ir.ENTRY_FIELDS), set(draft))
        self.assertEqual(set(ir.ENTRY_FIELDS) | {'attribution'}, set(draft))
        stripped = {k: v for k, v in draft.items() if k != 'attribution'}
        self.assertNotEqual(content_hash(stripped), draft['sha256'])
        with self.assertRaisesRegex(ValueError, 'Interface hash mismatch'):
            ir.validate_entry(stripped)

    def test_apply_host_requires_explicit_operator_allowlist(self):
        """kittrial-pscp r2 (codexrev S2): apply_host refuses operators=None for draft, revise, and accept."""
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        self.apply_host(payload(operation='revise', operation_id='ops-none-setup', revision=2,
                                expected_sha256=rev1['sha256'],
                                compatibility={'rule': 'additive-within-major', 'change': 'additive'}))
        draft = self.entry()['proposed']
        writes = len(self.native.writes())
        for label, body in [
            ('draft', payload(operation='draft', operation_id='none-draft', key='iface.noneops.v1',
                              acceptance_state='accepted', acceptance=acceptance())),
            ('revise', payload(operation='revise', operation_id='none-revise', revision=3,
                               expected_sha256=draft['sha256'],
                               compatibility={'rule': 'additive-within-major', 'change': 'additive'})),
            ('accept', {'schema_version': 1, 'operation': 'accept', 'operation_id': 'none-accept',
                        'key': 'iface.quotes.v1', 'revision': 2, 'record_sha256': draft['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance()}),
        ]:
            with self.subTest(operation=label):
                ctx = self.host_context()
                with ir.context(ctx), self.assertRaisesRegex(ValueError, 'explicit server-side operator allowlist'):
                    ir.apply_host(body, OPERATOR, self.native, self.path, operators=None)
        self.assertEqual(writes, len(self.native.writes()))

    def test_unverified_attribution_marked_in_view_and_host_rev1_refusal_names_draft(self):
        """kittrial-pscp r2 (N3 & N4): view flags unverified attribution; host revise rev 1 names draft."""
        self.seed_accepted_v1()
        rev1 = self.entry()['record']
        # N4: host revise with revision=1 names admin.py interface-apply with operation "draft".
        bad_rev1 = payload(operation='revise', operation_id='host-rev1', revision=1,
                           expected_sha256=rev1['sha256'])
        with self.assertRaisesRegex(ValueError, r'admin\.py interface-apply with operation "draft"'):
            ir.validate_host_payload(bad_rev1)
        with self.assertRaisesRegex(ValueError, r'admin\.py interface-apply with operation "draft"'):
            self.apply_host(bad_rev1)

        # N3: legitimate host draft has proposed_attribution_verified=True and no unverified-attribution warning.
        self.apply_host(payload(operation='revise', operation_id='n3-legit-rev2', revision=2,
                                expected_sha256=rev1['sha256'],
                                compatibility={'rule': 'additive-within-major', 'change': 'additive'}))
        legit_view = self.entry()
        self.assertTrue(legit_view['proposed_attribution_verified'])
        self.assertFalse(any(w['code'] == 'unverified-attribution' for w in legit_view['warnings']))

        # Forged draft attribution (author mismatch) is flagged unverified in view.
        forged = copy.deepcopy(rev1)
        forged.update(revision=3, acceptance_state='draft',
                      compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                      attribution='written by host operator other-op on behalf of area area')
        forged['sha256'] = content_hash(forged)
        row = next(r for r in self.native.rows if 'interface' in r.get('labels', []))
        self.native.actor = OPERATOR
        self.native(['comments', 'add', row['id'], ir.KIND.entry_comment(forged), '--json'])
        forged_view = self.entry()
        self.assertFalse(forged_view['proposed_attribution_verified'])
        self.assertTrue(any(w['code'] == 'unverified-attribution' for w in forged_view['warnings']))


class AnchoredFreshIdReplayTests(unittest.TestCase):
    """kittrial-pscp r2 (fresh-id-replay & fresh-id-replay-tests MUST): all 6 anchored routes
    (host & web x interface, reference, capability) refuse fresh operation_ids targeting an
    already-written revision with zero new writes and zero new receipts, while preserving
    original-operation_id idempotent retries and stale-hash refusals."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.prog = self.root / 'prog'
        self.area = self.root / 'area'
        self.prog.mkdir()
        self.area.mkdir()
        self.native = RefNative()
        self.area_native = RefNative()
        self.native.seed('decision-42', issue_type='decision')
        self.area_native.seed('decision-42', issue_type='decision')
        self.projects = {'prog': self.native.rows, 'area': self.area_native.rows}
        for nat, path, key, text in [
            (self.native, self.prog, 'program.area.area', 'Area: area\nState: in'),
            (self.area_native, self.area, 'program.member-of', 'Program: prog\nState: in'),
        ]:
            nat.actor = OPERATOR
            rr.apply_native(
                {'schema_version': 1, 'operation': 'draft', 'operation_id': 'link-' + key, 'key': key,
                 'title': 'Link', 'statement': text, 'authority': {'type': 'decision', 'id': 'decision-42'},
                 'owner': 'person:example', 'review_by': payload()['review_by'], 'tags': [], 'decisions': [],
                 'acceptance_state': 'accepted', 'acceptance': acceptance()},
                OPERATOR, nat, path, operator=True, operators=[OPERATOR])

    def tearDown(self):
        self.temp.cleanup()

    def _receipts(self, project_dir, journal_name):
        jdir = project_dir / journal_name
        return sorted(p.name for p in jdir.glob('*.json')) if jdir.is_dir() else []

    def _iface_ctx(self, actor=None, web_uid=None):
        state = {}
        if web_uid:
            state = {'users': {web_uid: {'id': web_uid, 'disabled': False}},
                     'memberships': {'area': {web_uid: 'coordinator'}, 'prog': {web_uid: 'coordinator'}}}
        return ir.ProgramContext(
            'prog', lambda name: copy.deepcopy(self.projects.get(name)),
            operators=[OPERATOR], authority_state=state,
            memberships=state.get('memberships'), users=state.get('users'),
            may_propose=(lambda area: area == 'area') if web_uid else None,
            host_operator=actor)

    def test_interface_host_and_web_fresh_id_replay_refused_original_id_reconciles(self):
        uid = 'usr_' + 'f' * 16
        # 1. Host interface draft -> revise -> accept
        v1 = payload(operation='draft', operation_id='ih-v1', key='iface.replay.v1',
                     acceptance_state='accepted', acceptance=acceptance())
        self.native.actor = OPERATOR
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(v1)):
            r1 = ir.apply_host(v1, OPERATOR, self.native, self.prog, operators=[OPERATOR])
        # Fresh-id draft on existing key refused, zero receipts.
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.interface-requests')
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(v1)), self.assertRaisesRegex(ValueError, 'already exists'):
            ir.apply_host(dict(v1, operation_id='ih-v1-fresh'), OPERATOR, self.native, self.prog, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))

        v2 = payload(operation='revise', operation_id='ih-v2', key='iface.replay.v1', revision=2,
                     expected_sha256=r1['sha256'],
                     compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                     meaning='Host rev 2')
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(v2)):
            r2 = ir.apply_host(v2, OPERATOR, self.native, self.prog, operators=[OPERATOR])
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.interface-requests')
        # Fresh-id revise (same content, matching OR stale expected_sha256) refused with zero writes & zero new receipts.
        for fid, exp in [('ih-v2-fresh-same', r1['sha256']), ('ih-v2-fresh-stale', '0' * 64)]:
            bad = dict(v2, operation_id=fid, expected_sha256=exp)
            with ir.context(self._iface_ctx(actor=OPERATOR).prepare(bad)), \
                 self.assertRaisesRegex(ValueError, r'Revision 2 of iface\.replay\.v1 already exists'):
                ir.apply_host(bad, OPERATOR, self.native, self.prog, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))
        # Original-id retry reconciles idempotently.
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(v2)):
            r2_retry = ir.apply_host(v2, OPERATOR, self.native, self.prog, operators=[OPERATOR])
        self.assertTrue(r2_retry['reconciled'])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))

        acc2 = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'ih-acc2',
                'key': 'iface.replay.v1', 'revision': 2, 'record_sha256': r2['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance()}
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(acc2)):
            r3 = ir.apply_host(acc2, OPERATOR, self.native, self.prog, operators=[OPERATOR])
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.interface-requests')
        # Fresh-id accept (matching AND stale record_sha256) refused with zero writes & zero new receipts.
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(acc2)), \
             self.assertRaisesRegex(ValueError, 'already accepted'):
            ir.apply_host(dict(acc2, operation_id='ih-acc2-fresh'), OPERATOR, self.native, self.prog, operators=[OPERATOR])
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(acc2)), \
             self.assertRaisesRegex(ValueError, 'record_sha256 does not match'):
            ir.apply_host(dict(acc2, operation_id='ih-acc2-stale', record_sha256='0' * 64),
                          OPERATOR, self.native, self.prog, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))
        # Original-id accept retry reconciles.
        with ir.context(self._iface_ctx(actor=OPERATOR).prepare(acc2)):
            acc2_retry = ir.apply_host(acc2, OPERATOR, self.native, self.prog, operators=[OPERATOR])
        self.assertTrue(acc2_retry['reconciled'])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))

        # 2. Web interface revise + accept
        v4 = payload(operation='revise', operation_id='iw-v4', key='iface.replay.v1', revision=4,
                     expected_sha256=r3['sha256'],
                     compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                     meaning='Web rev 4')
        self.native.actor = uid
        with ir.context(self._iface_ctx(web_uid=uid).prepare(v4)):
            r4 = ir.apply_native(v4, uid, self.native, self.prog, operator=False, operators=[OPERATOR], web_service=True)
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.interface-requests')
        for fid, exp in [('iw-v4-fresh', r3['sha256']), ('iw-v4-stale', '0' * 64)]:
            bad = dict(v4, operation_id=fid, expected_sha256=exp)
            with ir.context(self._iface_ctx(web_uid=uid).prepare(bad)), \
                 self.assertRaisesRegex(ValueError, r'Revision 4 of iface\.replay\.v1 already exists'):
                ir.apply_native(bad, uid, self.native, self.prog, operator=False, operators=[OPERATOR], web_service=True)
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))
        with ir.context(self._iface_ctx(web_uid=uid).prepare(v4)):
            r4_retry = ir.apply_native(v4, uid, self.native, self.prog, operator=False, operators=[OPERATOR], web_service=True)
        self.assertTrue(r4_retry['reconciled'])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))

        acc4 = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'iw-acc4',
                'key': 'iface.replay.v1', 'revision': 4, 'record_sha256': r4['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance()}
        with ir.context(self._iface_ctx(web_uid=uid).prepare(acc4)):
            ir.apply_native(acc4, uid, self.native, self.prog, operator=True, operators=[OPERATOR], web_coordinator=True)
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.interface-requests')
        with ir.context(self._iface_ctx(web_uid=uid).prepare(acc4)), \
             self.assertRaisesRegex(ValueError, 'already accepted'):
            ir.apply_native(dict(acc4, operation_id='iw-acc4-fresh'), uid, self.native, self.prog,
                            operator=True, operators=[OPERATOR], web_coordinator=True)
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.interface-requests')))

    def test_reference_and_capability_host_and_web_fresh_id_replay_refused(self):
        uid = 'usr_' + 'c' * 16
        # Reference (host + web)
        ref_base = {'schema_version': 1, 'operation': 'propose', 'operation_id': 'ref-p1', 'key': 'ref.replay',
                    'title': 'Replay ref', 'statement': 'Initial statement',
                    'authority': {'type': 'decision', 'id': 'decision-42'},
                    'owner': 'person:example', 'review_by': payload()['review_by'], 'tags': [], 'decisions': []}
        self.native.actor = OPERATOR
        rr.apply_native(ref_base, OPERATOR, self.native, self.prog, operator=False, operators=[OPERATOR])
        ref_r1 = rr.KIND.find_entry(self.native.rows, 'ref.replay', [OPERATOR])['proposed']
        ref_rev2 = dict(ref_base, operation='revise', operation_id='ref-r2', revision=2,
                        expected_sha256=ref_r1['sha256'], statement='Rev 2')
        rr.apply_native(ref_rev2, OPERATOR, self.native, self.prog, operator=False, operators=[OPERATOR])
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.reference-requests')
        for fid, exp in [('ref-r2-fresh', ref_r1['sha256']), ('ref-r2-stale', '0' * 64)]:
            with self.assertRaisesRegex(ValueError, r'Revision 2 of ref\.replay already exists'):
                rr.apply_native(dict(ref_rev2, operation_id=fid, expected_sha256=exp),
                                OPERATOR, self.native, self.prog, operator=False, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.reference-requests')))
        self.assertTrue(rr.apply_native(ref_rev2, OPERATOR, self.native, self.prog, operator=False, operators=[OPERATOR])['reconciled'])
        # Web reference revise + host accept
        ref_r2 = rr.KIND.find_entry(self.native.rows, 'ref.replay', [OPERATOR])['proposed']
        ref_rev3 = dict(ref_base, operation='revise', operation_id='ref-web-r3', revision=3,
                        expected_sha256=ref_r2['sha256'], statement='Web rev 3')
        self.native.actor = uid
        rr.apply_native(ref_rev3, uid, self.native, self.prog, operator=False, operators=[OPERATOR], web_service=True)
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.reference-requests')
        with self.assertRaisesRegex(ValueError, r'Revision 3 of ref\.replay already exists'):
            rr.apply_native(dict(ref_rev3, operation_id='ref-web-r3-fresh'),
                            uid, self.native, self.prog, operator=False, operators=[OPERATOR], web_service=True)
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.reference-requests')))
        ref_r3 = rr.KIND.find_entry(self.native.rows, 'ref.replay', [OPERATOR])['proposed']
        self.native.actor = OPERATOR
        ref_acc = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'ref-acc3',
                   'key': 'ref.replay', 'revision': 3, 'record_sha256': ref_r3['sha256'],
                   'acceptance_state': 'accepted', 'acceptance': acceptance()}
        rr.apply_native(ref_acc, OPERATOR, self.native, self.prog, operator=True, operators=[OPERATOR])
        before_w, before_r = len(self.native.writes()), self._receipts(self.prog, '.reference-requests')
        with self.assertRaisesRegex(ValueError, 'already accepted'):
            rr.apply_native(dict(ref_acc, operation_id='ref-acc3-fresh'),
                            OPERATOR, self.native, self.prog, operator=True, operators=[OPERATOR])
        with self.assertRaisesRegex(ValueError, 'record_sha256 does not match'):
            rr.apply_native(dict(ref_acc, operation_id='ref-acc3-stale', record_sha256='0' * 64),
                            OPERATOR, self.native, self.prog, operator=True, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.native.writes()), self._receipts(self.prog, '.reference-requests')))

        # Capability (host + web)
        self.area_native.actor = OPERATOR
        cr.apply_native(cap_entry(operation='propose', operation_id='cap-p1', key='cap.replay'),
                        OPERATOR, self.area_native, self.area, operator=False, operators=[OPERATOR])
        cap_r1 = cr.KIND.find_entry(self.area_native.rows, 'cap.replay', [OPERATOR])['proposed']
        cap_rev2 = cap_entry(operation='revise', operation_id='cap-r2', key='cap.replay', revision=2,
                             expected_sha256=cap_r1['sha256'], summary='Host cap rev 2')
        cr.apply_native(cap_rev2, OPERATOR, self.area_native, self.area, operator=False, operators=[OPERATOR])
        before_w, before_r = len(self.area_native.writes()), self._receipts(self.area, '.capability-requests')
        for fid, exp in [('cap-r2-fresh', cap_r1['sha256']), ('cap-r2-stale', '0' * 64)]:
            with self.assertRaisesRegex(ValueError, r'Revision 2 of cap\.replay already exists'):
                cr.apply_native(dict(cap_rev2, operation_id=fid, expected_sha256=exp),
                                OPERATOR, self.area_native, self.area, operator=False, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.area_native.writes()), self._receipts(self.area, '.capability-requests')))
        self.assertTrue(cr.apply_native(cap_rev2, OPERATOR, self.area_native, self.area, operator=False, operators=[OPERATOR])['reconciled'])
        # Web capability revise + host accept
        cap_r2 = cr.KIND.find_entry(self.area_native.rows, 'cap.replay', [OPERATOR])['proposed']
        cap_rev3 = cap_entry(operation='revise', operation_id='cap-web-r3', key='cap.replay', revision=3,
                             expected_sha256=cap_r2['sha256'], summary='Web cap rev 3')
        self.area_native.actor = uid
        cr.apply_native(cap_rev3, uid, self.area_native, self.area, operator=False, operators=[OPERATOR], web_service=True)
        before_w, before_r = len(self.area_native.writes()), self._receipts(self.area, '.capability-requests')
        with self.assertRaisesRegex(ValueError, r'Revision 3 of cap\.replay already exists'):
            cr.apply_native(dict(cap_rev3, operation_id='cap-web-r3-fresh'),
                            uid, self.area_native, self.area, operator=False, operators=[OPERATOR], web_service=True)
        self.assertEqual((before_w, before_r), (len(self.area_native.writes()), self._receipts(self.area, '.capability-requests')))
        cap_r3 = cr.KIND.find_entry(self.area_native.rows, 'cap.replay', [OPERATOR])['proposed']
        self.area_native.actor = OPERATOR
        cap_acc = {'schema_version': 1, 'operation': 'accept', 'operation_id': 'cap-acc3',
                   'key': 'cap.replay', 'revision': 3, 'record_sha256': cap_r3['sha256'],
                   'acceptance_state': 'accepted', 'acceptance': acceptance()}
        cr.apply_native(cap_acc, OPERATOR, self.area_native, self.area, operator=True, operators=[OPERATOR])
        before_w, before_r = len(self.area_native.writes()), self._receipts(self.area, '.capability-requests')
        with self.assertRaisesRegex(ValueError, 'already accepted'):
            cr.apply_native(dict(cap_acc, operation_id='cap-acc3-fresh'),
                            OPERATOR, self.area_native, self.area, operator=True, operators=[OPERATOR])
        with self.assertRaisesRegex(ValueError, 'record_sha256 does not match'):
            cr.apply_native(dict(cap_acc, operation_id='cap-acc3-stale', record_sha256='0' * 64),
                            OPERATOR, self.area_native, self.area, operator=True, operators=[OPERATOR])
        self.assertEqual((before_w, before_r), (len(self.area_native.writes()), self._receipts(self.area, '.capability-requests')))
