"""kittrial-5bb.669: a void's validity is fixed when the void is made (the scores model, Slice 2).

The decision (PM, 2026-12-06) on the KNOWN DEVIATION of Slice 1 r1-r8, where "voided by a
coordinator" was judged at every read against the author's live standing, so a grant taken back,
an account lowered or disabled, or a key that lapsed, expired or was rotated stopped counting the
voids it made, and a grant given again made them count again: key lifetimes moved scores.

* A void by standing (not the assessor's own) is written with the authority evidence of the moment
  it is made (``agent_scores.void_authority``: the kind of grant, who held it, the credential a
  credential's standing was judged through, the project, the time). A void by standing that cannot
  name its standing is refused: nothing is written. The assessor's own void needs none.
* The fold reads that evidence, never the live standing: evidence valid on its face, whose holder
  is the void's own native author, counts whatever became of the grant, the role, the account or
  the key since. A void written before the model carries no evidence and is judged live, as it was.
* A credential revoked AS COMPROMISED states the compromise time. Voids made with it after that
  time are LISTED (``listed_voids`` in the report) for review; no score moves until an operator
  reverses one, and that reversal is an explicit, recorded operator void of the void record
  (``admin.py void-record``, ``recovery``'s record with its provenance checks), never automatic.
"""
import hashlib
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import agent_scores  # noqa: E402
import http_auth  # noqa: E402
import recovery  # noqa: E402
import reserved_comments  # noqa: E402
import review_workflow  # noqa: E402
import test_http_agent_scores as http_scores  # noqa: E402
import test_http_agents as agents  # noqa: E402
import test_scores_endpoint_authority as authority  # noqa: E402
from requirements import canonical_bytes  # noqa: E402
from test_agent_scores import NOW, assessment_comment, contrib_payload, iso, review_comment, task_row  # noqa: E402

PROJECT = 'proj-669'
#: Account and agent ids in the exact shape the service issues (``http_authority.HTTP_ACTOR_ID``):
#: a party's key drops a worker label after an account id of that shape, and nothing else.
BUILDER, ASSESSOR, COORD, AGENT = 'usr_00000000000000f1', 'rev-1', 'usr_00000000000000c1', 'agent_00000000000000e1'
OTHER = 'usr_00000000000000b1'
CREDENTIAL = 'cred_agent'
#: The author's lane with its one assessment standing, and with that assessment voided.
ASSESSED, VOIDED = (2, 0, 0), (0, 1, 1)
T0 = NOW - timedelta(days=1)


def void_payload(task, target, operation='void-1'):
    return {'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': operation, 'task': task,
            'target_comment_id': target, 'reason': 'checked again by a coordinator'}


def assessed_row(task='t-669', builder=BUILDER, assessor=ASSESSOR, at=T0):
    """One closed task: the builder's delivery and the assessor's 0 held / 2 refuted on it."""
    return task_row(task, assignee=builder, status='closed', comments=[
        review_comment(task + '-delivery', builder, at, contrib_payload(task, task + '-op1')),
        assessment_comment(task + '-assess', assessor, at + timedelta(minutes=10), {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': task + '-a1',
            'task': task, 'subject_actor': builder, 'subject_comment_id': task + '-delivery',
            'subject_role': 'builder', 'claims_held': 0, 'claims_refuted': 2}),
    ])


def stored_void(cid, author, at, payload, evidence):
    """A void record as the kit stores it: the caller's payload, and the evidence when it stands by
    something other than the assessor's own hand."""
    body = dict(payload, **({'authority': evidence} if evidence is not None else {}))
    return {'id': cid, 'author': author, 'created_at': iso(at) if isinstance(at, datetime) else at,
            'text': agent_scores.SCORE_ASSESSMENT_VOID_PREFIX + canonical_bytes(body).decode('utf-8')}


def totals(report, actor=BUILDER):
    """The lane's (did not match, voided, unassessed)."""
    honest = {row['actor']: row for row in report['by_lane']}[actor]['honest_totals']
    return honest['claims_did_not_match'], honest['assessments_voided'], honest['unassessed_count']


class Recorder:
    """A ``run`` for the writers: the export, and ``comments add`` landing on the task under ``author``."""

    def __init__(self, rows, author):
        self.rows, self.author, self.calls, self.written = rows, author, [], []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv == ['export', '--all']:
            return ''.join(json.dumps(row) + '\n' for row in self.rows)
        if argv[:2] == ['comments', 'add']:
            cid = 'c-%d' % (len(self.written) + 1)
            self.written.append(argv[3])
            for row in self.rows:
                if row['id'] == argv[2]:
                    row['comments'].append({'id': cid, 'author': self.author, 'text': argv[3],
                                            'created_at': iso(NOW)})
            return json.dumps({'id': cid, 'created_at': iso(NOW)})
        raise AssertionError('unexpected argv: %r' % (argv,))


def operator_void_payload(target, original, operation='opvoid-1', operator='op-1', task='t-669',
                          reason='the key that made this void was compromised'):
    """The operator void of the comment ``target`` whose exact bytes are ``original`` (recovery's record)."""
    return recovery.bound({'schema_version': 1, 'operation': 'void-record', 'operation_id': operation,
                           'task': task, 'target': target, 'target_kind': 'score-assessment-void',
                           'target_sha256': hashlib.sha256(original.encode('utf-8')).hexdigest(),
                           'original': original, 'reason': reason, 'disposition': 'void'}, operator, task)


def operator_void_comment(cid, payload, author='op-1', at=NOW):
    return {'id': cid, 'author': author, 'created_at': iso(at) if isinstance(at, datetime) else at,
            'text': recovery.PREFIX + canonical_bytes(payload).decode('utf-8')}


def registry(compromised_at=None, credential=CREDENTIAL):
    """A registry view with the coordinator's agent and its one credential, revoked, and the stated
    compromise time on it when there is one."""
    record = {'id': credential, 'agent_id': AGENT, 'user_id': COORD, 'revoked': True, 'expires_at': 0.0}
    if compromised_at is not None:
        record['compromised_at'] = compromised_at if isinstance(compromised_at, str) else iso(compromised_at)
    return {'agents': {AGENT: {'id': AGENT, 'enabled': True, 'owner': COORD, 'projects': [PROJECT]}},
            'credentials': {credential: record}}


def agent_evidence(credential=CREDENTIAL, at=NOW):
    return agent_scores.void_authority('agent-grant', AGENT, credential_id=credential, project=PROJECT, at=at)


class VoidAuthorityEvidenceTests(unittest.TestCase):
    """The evidence a void by standing is written with, and what the fold makes of it."""

    def fold(self, rows, **kw):
        return agent_scores.compute_scores(rows, now=NOW, days=30, **kw)

    def test_a_void_by_standing_is_written_with_the_evidence_of_its_moment_and_counts_after_the_grant_is_gone(self):
        rows = [assessed_row()]
        run = Recorder(rows, COORD)
        evidence = agent_scores.void_authority('role', COORD, project=PROJECT, at=NOW)
        self.assertEqual({'kind': 'role', 'holder': COORD, 'credential_id': None, 'project': PROJECT,
                          'time': iso(NOW)}, evidence)
        done = agent_scores.execute_void(rows, 't-669', COORD, void_payload('t-669', 't-669-assess'), run,
                                         coordinators={COORD}, authority=evidence)
        self.assertEqual(['void-1'], [done['operation_id']])
        stored = json.loads(run.written[0][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
        self.assertEqual(void_payload('t-669', 't-669-assess'), {k: v for k, v in stored.items() if k != 'authority'})
        self.assertEqual(evidence, stored['authority'])
        # The grant is gone at the read, and the account with it: the void stands.
        self.assertEqual(VOIDED, totals(self.fold(rows, coordinators=set())))
        self.assertEqual(VOIDED, totals(self.fold(rows, coordinators={COORD})))
        self.assertEqual([], self.fold(rows)['listed_voids'])

    def test_a_void_by_standing_that_cannot_name_its_standing_is_refused_and_nothing_is_written(self):
        rows = [assessed_row()]
        evidence = agent_scores.void_authority('role', COORD, project=PROJECT, at=NOW)
        for authority in (None, {}, dict(evidence, kind='superuser'), dict(evidence, time='yesterday'),
                          dict(evidence, holder=OTHER), dict(evidence, project=None),
                          dict(evidence, credential_id='cred-x'), 'role'):
            with self.subTest(authority=authority):
                run = Recorder(rows, COORD)
                with self.assertRaises(ValueError):
                    agent_scores.execute_void(rows, 't-669', COORD, void_payload('t-669', 't-669-assess'), run,
                                              coordinators={COORD}, authority=authority)
                self.assertEqual([], run.written)
        self.assertEqual(ASSESSED, totals(self.fold(rows, coordinators={COORD})))

    def test_the_assessors_own_void_is_written_without_evidence_and_counts(self):
        rows = [assessed_row()]
        run = Recorder(rows, ASSESSOR)
        agent_scores.execute_void(rows, 't-669', ASSESSOR, void_payload('t-669', 't-669-assess'), run)
        stored = json.loads(run.written[0][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
        self.assertEqual(void_payload('t-669', 't-669-assess'), stored)
        self.assertNotIn('authority', stored)
        self.assertEqual(VOIDED, totals(self.fold(rows, coordinators=set())))
        # Evidence offered for an own void changes nothing: it is the assessor's hand that retires it.
        rows = [assessed_row()]
        run = Recorder(rows, ASSESSOR)
        agent_scores.execute_void(rows, 't-669', ASSESSOR, void_payload('t-669', 't-669-assess'), run,
                                  authority=agent_scores.void_authority('role', COORD, project=PROJECT, at=NOW))
        self.assertNotIn('authority', json.loads(run.written[0][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):]))

    def test_an_exact_retry_reconciles_on_the_callers_payload_however_the_clock_moved(self):
        rows = [assessed_row()]
        run = Recorder(rows, COORD)
        first = agent_scores.execute_void(rows, 't-669', COORD, void_payload('t-669', 't-669-assess'), run,
                                          coordinators={COORD}, authority=agent_scores.void_authority(
                                              'role', COORD, project=PROJECT, at=NOW))
        again = agent_scores.execute_void(rows, 't-669', COORD, void_payload('t-669', 't-669-assess'), run,
                                          coordinators={COORD}, authority=agent_scores.void_authority(
                                              'role', COORD, project=PROJECT, at=NOW + timedelta(hours=3)))
        self.assertTrue(again['reconciled'])
        self.assertEqual(first['comment_id'], again['comment_id'])
        self.assertEqual(1, len(run.written))
        # The same operation id with the caller's own payload changed is still another record: refused.
        changed = dict(void_payload('t-669', 't-669-assess'), reason='changed my mind')
        with self.assertRaises(ValueError) as refused:
            agent_scores.execute_void(rows, 't-669', COORD, changed, run, coordinators={COORD},
                                      authority=agent_scores.void_authority('role', COORD, project=PROJECT, at=NOW))
        self.assertIn('already names a different void', str(refused.exception))
        # A retry that can no longer name its standing is refused as a first write without it is.
        with self.assertRaises(agent_scores.ScorePermissionError):
            agent_scores.execute_void(rows, 't-669', COORD, void_payload('t-669', 't-669-assess'), run,
                                      coordinators={COORD})
        self.assertEqual(1, len(run.written))

    def test_evidence_whose_holder_is_not_the_voids_own_author_counts_for_nothing(self):
        # Planted by a writer with direct tracker access: another party's evidence on its own void,
        # counted by nobody's live standing either.
        evidence = agent_scores.void_authority('role', COORD, project=PROJECT, at=NOW)
        for author in ('mallory', COORD + '/worker1', COORD + '/label'):
            with self.subTest(author=author):
                rows = [assessed_row()]
                rows[0]['comments'].append(stored_void('v-planted', author, NOW,
                                                        void_payload('t-669', 't-669-assess'), evidence))
                self.assertEqual(ASSESSED, totals(self.fold(rows, coordinators={COORD, 'mallory'})))
        # The agent's grant is the agent's own hand: the credential names it, and the agent is the author.
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-agent', AGENT, NOW, void_payload('t-669', 't-669-assess'),
                                                agent_evidence()))
        self.assertEqual(VOIDED, totals(self.fold(rows, coordinators=set())))
        # The assessor carrying the agent's evidence is the assessor's own void anyway.
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-agent', ASSESSOR, NOW, void_payload('t-669', 't-669-assess'),
                                                agent_evidence()))
        self.assertEqual(VOIDED, totals(self.fold(rows, coordinators=set())))
        # The account is not the agent: the agent's evidence on the account's own void is nothing.
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-agent', COORD, NOW, void_payload('t-669', 't-669-assess'),
                                                agent_evidence()))
        self.assertEqual(ASSESSED, totals(self.fold(rows, coordinators={COORD})))

    def test_an_agents_grant_needs_its_credential_and_its_project_on_the_evidence(self):
        for broken in (dict(credential_id=None), dict(project=None), dict(credential_id=''), dict(holder='')):
            with self.subTest(broken=broken):
                kwargs = dict(credential_id=CREDENTIAL, project=PROJECT, at=NOW)
                kwargs.update(broken)
                holder = kwargs.pop('holder', AGENT)
                with self.assertRaises(ValueError):
                    agent_scores.void_authority('agent-grant', holder, **kwargs)
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-agent', AGENT, NOW, void_payload('t-669', 't-669-assess'),
                                                dict(agent_evidence(), credential_id=None)))
        self.assertEqual(ASSESSED, totals(self.fold(rows, coordinators={AGENT})))

    def test_a_void_written_before_the_model_is_judged_live_as_it_was(self):
        # Two tasks of one lane, voided by the same hand: a record written before the model (no
        # evidence) and one written with it. One fold judges the first live, as it always did, and
        # the second on its evidence alone.
        rows = [assessed_row(), assessed_row('t-669-b')]
        rows[0]['comments'].append(stored_void('v-legacy', COORD, NOW, void_payload('t-669', 't-669-assess'), None))
        rows[1]['comments'].append(stored_void('v-evidenced', COORD, NOW, void_payload('t-669-b', 't-669-b-assess', 'void-2'),
                                               agent_scores.void_authority('role', COORD, project=PROJECT, at=NOW)))
        self.assertEqual((0, 2, 2), totals(self.fold(rows, coordinators={COORD})))
        # The standing is gone: the legacy record stops counting, as before; the evidenced one stands.
        self.assertEqual((2, 1, 1), totals(self.fold(rows, coordinators=set())))
        # A legacy record under the account's label was a worker's: nobody's standing, as before.
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-legacy', COORD + '/worker1', NOW,
                                               void_payload('t-669', 't-669-assess'), None))
        self.assertEqual(ASSESSED, totals(self.fold(rows, coordinators={COORD})))


class CompromiseListingTests(unittest.TestCase):
    """A credential revoked as compromised lists the voids made with it after the stated time."""

    def rows(self, voided_at, credential=CREDENTIAL):
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-669', AGENT, voided_at, void_payload('t-669', 't-669-assess'),
                                                agent_evidence(credential, at=voided_at)))
        return rows

    def listing(self, rows, **kw):
        return agent_scores.compute_scores(rows, now=NOW, days=30, **kw)['listed_voids']

    def test_the_voids_made_with_a_compromised_credential_after_the_stated_time_are_listed(self):
        compromised, voided = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
        report = agent_scores.compute_scores(self.rows(voided), now=NOW, days=30,
                                             authority_state=registry(compromised))
        self.assertEqual([{'void_comment_id': 'v-669', 'assessment_comment_id': 't-669-assess', 'task': 't-669',
                           'credential_id': CREDENTIAL, 'agent_id': AGENT, 'compromised_at': iso(compromised),
                           'voided_at': iso(voided), 'reversed': False}], report['listed_voids'])
        # Listed, and still counted: the listing moves no score.
        self.assertEqual(VOIDED, totals(report))
        # A lane filter narrows the listing as it narrows the tables: the void maker's lane keeps
        # it, another lane's page has none of it, and no filter keeps all of it.
        self.assertEqual(report['listed_voids'], agent_scores.filter_scores(report, lane=AGENT)['listed_voids'])
        self.assertEqual([], agent_scores.filter_scores(report, lane=BUILDER)['listed_voids'])
        self.assertEqual(report['listed_voids'], agent_scores.filter_scores(report)['listed_voids'])
        # Made before the stated compromise time: the key was sound then, nothing to review.
        self.assertEqual([], self.listing(self.rows(compromised - timedelta(minutes=1)),
                                          authority_state=registry(compromised)))
        # Strictly after: a void at the exact compromise moment is NOT listed (s2r5-m4).
        self.assertEqual(0, len(self.listing(self.rows(compromised), authority_state=registry(compromised))))
        # Revoked, but not as compromised; compromised at an unreadable time; another credential's
        # compromise; a void made under another credential: nothing is listed.
        for state in (registry(), registry('not a time'), registry(compromised, credential='cred-other')):
            self.assertEqual([], self.listing(self.rows(voided), authority_state=state))
        self.assertEqual([], self.listing(self.rows(voided, credential='cred-other'),
                                          authority_state=registry(compromised)))
        # No registry to read: nothing is listed.
        self.assertEqual([], self.listing(self.rows(voided)))

    def test_a_listing_names_the_void_makers_lane_alone_under_the_own_scope(self):
        compromised, voided = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
        rows, state = self.rows(voided), registry(compromised)
        own = agent_scores.compute_scores(rows, now=NOW, days=30, authority_state=state, scope='own',
                                          actor=COORD, own_actors=[AGENT])
        self.assertEqual(['v-669'], [entry['void_comment_id'] for entry in own['listed_voids']])
        for actor in (BUILDER, ASSESSOR, 'someone-else'):
            self.assertEqual([], self.listing(rows, authority_state=state, scope='own', actor=actor))

    def test_a_stated_compromise_moves_the_context_a_cached_report_is_judged_by(self):
        # ``credentials`` is a volatile part of the authority document (every request rewrites it),
        # so a cache key must still move when a compromise time is stated on a credential.
        rows = self.rows(T0 + timedelta(hours=2))
        before = agent_scores.memory_signature(rows, registry(), None, None, PROJECT)
        self.assertEqual(before, agent_scores.memory_signature(rows, registry(), None, None, PROJECT))
        self.assertNotEqual(before, agent_scores.memory_signature(rows, registry(T0), None, None, PROJECT))
        self.assertEqual(agent_scores.memory_signature(rows, registry(T0), None, None, PROJECT),
                         agent_scores.memory_signature(rows, dict(registry(T0), audit=[{'n': 1}]), None, None,
                                                                PROJECT))

    def test_the_listing_survives_the_registry_pruning_of_the_credential(self):
        # The credential record is what the listing reads: the service never prunes one that states
        # a compromise (the other dead ones it does).
        service = http_auth.Service.__new__(http_auth.Service)
        dead = [{'id': 'cred-%02d' % index, 'agent_id': AGENT, 'revoked': True, 'issued_raw': float(index)}
                for index in range(1, 13)]
        compromised = dict(dead[0], compromised_at=iso(T0))
        state = {'credentials': {record['id']: record for record in dead}, 'credential_tokens': {}}
        state['credentials'][compromised['id']] = compromised
        service.store = types.SimpleNamespace(state=state, now=lambda: NOW.timestamp())
        self.assertGreater(service.store.now(), max(record['issued_raw'] for record in dead))
        with mock.patch.object(service, '_credential_live', return_value=False):
            service._prune_agent_credentials({'id': AGENT}, moment=1.0e12)
        # The newest few dead keys are kept, and the compromised oldest one with them.
        self.assertEqual({'cred-01'} | {'cred-%02d' % index for index in range(8, 13)}, set(state['credentials']))


class OperatorUnvoidTests(unittest.TestCase):
    """An explicit, recorded operator void of a void record reverses it; nothing else does."""

    def rows(self, operator='op-1', evidence=True, voided_at=T0 + timedelta(hours=2)):
        rows = [assessed_row()]
        void = stored_void('v-669', AGENT if evidence else COORD, voided_at, void_payload('t-669', 't-669-assess'),
                           agent_evidence(at=voided_at) if evidence else None)
        rows[0]['comments'].append(void)
        if operator is not None:
            rows[0]['comments'].append(operator_void_comment(
                'ov-669', operator_void_payload('v-669', void['text']), author=operator, at=NOW))
        return rows

    def test_the_score_void_is_a_kind_an_operator_may_void(self):
        self.assertEqual(reserved_comments.SCORE_ASSESSMENT_VOID_PREFIX,
                         recovery.KIND_PREFIXES['score-assessment-void'])
        self.assertNotIn('score-assessment', recovery.KIND_PREFIXES)

    def test_an_operators_void_of_a_void_record_reverses_it_and_the_fold_reads_it_under_the_operators(self):
        self.assertEqual(ASSESSED, totals(agent_scores.compute_scores(self.rows(), now=NOW, days=30,
                                                                      operators=['op-1'])))
        # Operators the record's author is not on authorise nobody: it is there and reverses nothing.
        for operators in (None, (), ['op-2']):
            with self.subTest(operators=operators):
                self.assertEqual(VOIDED, totals(agent_scores.compute_scores(
                    self.rows('op-2'), now=NOW, days=30, operators=operators or ())))
                self.assertEqual(VOIDED, totals(agent_scores.compute_scores(
                    self.rows(), now=NOW, days=30, operators=operators or ())))
        # A record naming the ASSESSMENT itself is not a void of a void record: invalid, no effect.
        rows = [assessed_row()]
        rows[0]['comments'].append(stored_void('v-669', AGENT, NOW, void_payload('t-669', 't-669-assess'),
                                                agent_evidence()))
        rows[0]['comments'].append(operator_void_comment(
            'ov-wrong', operator_void_payload('t-669-assess', rows[0]['comments'][1]['text']), at=NOW))
        self.assertEqual(VOIDED, totals(agent_scores.compute_scores(rows, now=NOW, days=30, operators=['op-1'])))
        voids, targets, invalid = recovery.records(self.rows()[0], ['op-1'])
        self.assertEqual(['v-669'], sorted(targets))
        self.assertEqual([], invalid)
        self.assertEqual(([], {}, ['ov-669']), recovery.records(self.rows()[0], ['op-2']))

    def test_apply_void_writes_the_unvoid_on_the_host_and_refuses_it_over_the_contributor_transport(self):
        rows = self.rows(operator=None)
        run = Recorder(rows, 'op-1')
        payload = operator_void_payload('v-669', rows[0]['comments'][2]['text'])
        with self.assertRaises(ValueError) as refused:
            review_workflow.apply_void(rows, 't-669', 'op-1', payload, run)
        self.assertIn('admin.py void-record', str(refused.exception))
        with self.assertRaises(ValueError) as refused:
            review_workflow.apply_void(rows, 't-669', 'op-1', payload, run, operator=True, operators=['op-2'])
        self.assertIn('not a server-side configured operator', str(refused.exception))
        self.assertEqual([], run.written)
        done = review_workflow.apply_void(rows, 't-669', 'op-1', payload, run, operator=True, operators=['op-1'])
        self.assertEqual(('v-669', False), (done['target'], done['reconciled']))
        self.assertEqual(1, len(run.written))
        self.assertEqual(ASSESSED, totals(agent_scores.compute_scores(rows, now=NOW, days=30, operators=['op-1'])))
        # The same operation again reconciles; a second void of the same target under another id is refused.
        again = review_workflow.apply_void(rows, 't-669', 'op-1', payload, run, operator=True, operators=['op-1'])
        self.assertTrue(again['reconciled'])
        with self.assertRaises(ValueError) as refused:
            review_workflow.apply_void(rows, 't-669', 'op-1',
                                       operator_void_payload('v-669', rows[0]['comments'][2]['text'],
                                                             operation='opvoid-2'),
                                       run, operator=True, operators=['op-1'])
        self.assertIn('already targets', str(refused.exception))
        self.assertEqual(1, len(run.written))

    def test_a_listed_void_is_reversed_only_by_the_operator_and_the_listing_says_so(self):
        state = registry(T0 + timedelta(hours=1))
        listed = agent_scores.compute_scores(self.rows(operator=None), now=NOW, days=30, authority_state=state)
        self.assertEqual([(False, VOIDED)], [(entry['reversed'], totals(listed)) for entry in listed['listed_voids']])
        reversed_report = agent_scores.compute_scores(self.rows(), now=NOW, days=30, authority_state=state,
                                                      operators=['op-1'])
        self.assertEqual([(True, ASSESSED)], [(entry['reversed'], totals(reversed_report))
                                              for entry in reversed_report['listed_voids']])
        # The operator's record by nobody the host lists reverses nothing: listed, and still counted.
        nobody = agent_scores.compute_scores(self.rows('op-2'), now=NOW, days=30, authority_state=state,
                                             operators=['op-1'])
        self.assertEqual([(False, VOIDED)], [(entry['reversed'], totals(nobody)) for entry in nobody['listed_voids']])


class RevokeAsCompromisedTests(agents.AgentHarness):
    """``POST .../credentials/<id>/revoke`` with ``compromised_at``: the one time the listing reads."""

    def setUp(self):
        super().setUp()
        admin = self.admin_token()
        self.create_account(admin, 'alice', 'synthetic-password-1')
        self.alice, self.alice_user = self.login('alice', 'synthetic-password-1')
        self.alice_id = self.alice_user['id']
        self.agent, _, made = self.agent_secret(self.alice, name='Alice agent', scopes=['read'])
        self.credential = made['credential']['id']

    def revoke(self, credential, body, key):
        return self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (self.agent, credential), body,
                            token=self.alice, key='revoke-compromised-' + key)

    def stored(self, credential=None):
        return self.service.state['credentials'][credential or self.credential]

    def audits(self, credential=None):
        return [e for e in self.service.state['audit'] if e.get('action') == 'agents.credentials.revoked'
                and e.get('outcome') == 'committed' and e.get('target_credential_id') == (credential or self.credential)]

    def statements(self, credential=None):
        """The audit's own records of a key stated compromised after it was revoked."""
        return [e for e in self.service.state['audit'] if e.get('action') == 'agents.credentials.compromised'
                and e.get('outcome') == 'committed' and e.get('target_credential_id') == (credential or self.credential)]

    def shown(self, credential=None):
        res = self.request('GET', '/v1/agents/%s' % self.agent, token=self.alice)
        self.assertEqual(200, res.status, res.data)
        return {c['id']: c for c in res.data['credentials']}[credential or self.credential]

    def history_kinds(self):
        res = self.request('GET', '/v1/agents/%s/history' % self.agent, token=self.alice)
        self.assertEqual(200, res.status, res.data)
        return [(row['kind'], row.get('credential')) for row in res.data['items']]

    def test_a_revoke_that_states_a_compromise_time_keeps_it_on_the_credential_shows_it_and_audits_it(self):
        at = http_auth.now_iso(self.service._now() - 3600)
        answer = self.revoke(self.credential, {'compromised_at': at}, 'c1')
        self.assertIn(answer.status, (200, 204), answer.data)
        self.assertTrue(self.stored()['revoked'])
        self.assertEqual(at, self.stored().get('compromised_at'))
        self.assertEqual(1, len(self.audits()))
        self.assertEqual(at, self.audits()[0].get('compromised_at'))
        # The revocation's own event carries the time: no separate statement is audited.
        self.assertEqual([], self.statements())
        self.assertEqual(at, self.shown().get('compromised_at'))
        # A manual revoke carries no compromise time.
        second = self.request('POST', '/v1/agents/%s/credentials' % self.agent, {}, token=self.alice)
        self.assertEqual(201, second.status, second.data)
        cid = second.data['credential']['id']
        answer = self.revoke(cid, {}, 'manual')
        self.assertIn(answer.status, (200, 204), answer.data)
        self.assertTrue(self.stored(cid)['revoked'])
        self.assertNotIn('compromised_at', self.stored(cid))
        self.assertNotIn('compromised_at', self.shown(cid))

    def test_the_compromise_time_is_stated_once_on_a_key_however_often_it_is_retried(self):
        at = http_auth.now_iso(self.service._now() - 3600)
        later = http_auth.now_iso(self.service._now() - 1800)
        # On a key already revoked: the time is set, and the revoke is not audited twice; the
        # statement is audited once on its own, and the agent's history shows it.
        self.assertIn(self.revoke(self.credential, {}, 'first').status, (200, 204))
        self.assertEqual(1, len(self.audits()))
        self.assertEqual([], self.statements())
        self.assertIn(self.revoke(self.credential, {'compromised_at': at}, 'then').status, (200, 204))
        self.assertEqual(at, self.stored()['compromised_at'])
        self.assertEqual(1, len(self.audits()))
        self.assertEqual([(at, self.agent, self.alice_id)], [
            (e.get('compromised_at'), e.get('agent_id'), e.get('user_id')) for e in self.statements()])
        self.assertEqual(('credential stated compromised', self.credential), self.history_kinds()[0])
        # The same time again is a retry; another time is a conflict, and the first one stands.
        self.assertIn(self.revoke(self.credential, {'compromised_at': at}, 'again').status, (200, 204))
        self.assertEqual(at, self.stored()['compromised_at'])
        self.assertEqual(1, len(self.audits()))
        self.assertEqual(1, len(self.statements()))
        refused = self.revoke(self.credential, {'compromised_at': later}, 'other')
        self.assertEqual(409, refused.status, refused.data)
        self.assertEqual(at, self.stored()['compromised_at'])
        self.assertEqual(1, len(self.audits()))
        self.assertEqual(1, len(self.statements()))

    def test_a_compromise_time_that_is_not_a_readable_past_moment_is_refused_and_nothing_changes(self):
        future = http_auth.now_iso(self.service._now() + 3600)
        at = http_auth.now_iso(self.service._now() - 60)
        for index, body in enumerate(({'compromised_at': 'yesterday'}, {'compromised_at': None},
                                      {'compromised_at': ''}, {'compromised_at': 7}, {'compromised_at': future},
                                      {'compromised_at': at, 'force': True}, {'compromised': True})):
            with self.subTest(body=body):
                answer = self.revoke(self.credential, body, 'bad-%d' % index)
                self.assertIn(answer.status, (400, 422), answer.data)
                self.assertFalse(self.stored().get('revoked'))
                self.assertNotIn('compromised_at', self.stored())
                self.assertEqual([], self.audits())
        # The control: the same key, a readable past moment, is revoked and keeps it.
        answer = self.revoke(self.credential, {'compromised_at': at}, 'good')
        self.assertIn(answer.status, (200, 204), answer.data)
        self.assertEqual(at, self.stored()['compromised_at'])


@http_scores.without_inherited_tests
class VoidValidityOnTheService(http_scores.ReviewR7Pins):
    """kittrial-5bb.669 over the web service, in process: what a void is written with, and what a
    later lapse, expiry or rotation of a key or a grant does to the score (nothing)."""

    def setUp(self):
        super().setUp()
        self.a2_credential = next(cid for cid, c in self.service.state['credentials'].items()
                                  if c.get('agent_id') == self.a2_id and not c.get('revoked'))

    def _void_records(self, subject_actor, project=None):
        project = project or self.alpha
        tid = self.deliveries[subject_actor][0]
        return [payload for kind, payload in (agent_scores._classify(c.get('text'))
                for c in self.backend._task(project, tid).get('comments') or ()) if kind == 'void']

    def _report(self, token, project=None, query=''):
        res = self.request('GET', '/v1/projects/%s/scores?days=30%s' % (project or self.alpha, query), token=token)
        self.assertEqual(200, res.status, res.data)
        return res.data

    @staticmethod
    def _standing(evidence):
        return {k: v for k, v in evidence.items() if k != 'time'}

    def test_a_granted_agents_void_is_written_with_its_keys_evidence_and_outlives_the_grant_the_key_and_the_agent(self):
        target = self._assess(self.a1_actor, 'assess-669-1')
        self._grant(self.a2_id, True)
        done = self._void(self.a2_secret, self.a1_actor, target, 'void-669-1')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.alex))
        evidence = self._void_records(self.a1_actor)[0]['authority']
        self.assertEqual({'kind': 'agent-grant', 'holder': self.a2_id, 'credential_id': self.a2_credential,
                          'project': self.alpha}, self._standing(evidence))
        self.assertTrue(evidence['time'].endswith('Z'), evidence)
        # The grant taken back: the next write is refused, and no read moves.
        self._grant(self.a2_id, False)
        refused = self._void(self.a2_secret, self.a1_actor, target, 'void-669-2')
        self.assertEqual(403, refused.status, refused.data)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        self._grant(self.a2_id, True)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        # The key the void was made with is rotated for a newer one it keeps: nothing moves, the old
        # key writes nothing more, and the newer key's void is a new record under its own evidence.
        # created_at has one-second resolution, and kittrial-5bb.630 judges `keep` by it: in a fast
        # run both keys fall in one second and neither is the newer, so the older key's issue time is
        # set a second back, as the 630 tests move their clock between two issues.
        self.service.state['credentials'][self.a2_credential]['created_at'] = \
            http_auth.now_iso(self.service._now() - 1)
        issued = self.request('POST', '/v1/agents/%s/credentials' % self.a2_id, {}, token=self.alex)
        self.assertEqual(201, issued.status, issued.data)
        newer = issued.data['credential']
        rotated = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (self.a2_id, self.a2_credential),
                               {'keep': newer['id']}, token=self.alex, key='revoke-669-rotate')
        self.assertIn(rotated.status, (200, 204), rotated.data)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        self.assertEqual(401, self._void(self.a2_secret, self.a1_actor, target, 'void-669-3').status)
        second = self._assess(self.a2_actor, 'assess-669-4')
        done = self._void(newer['secret'], self.a2_actor, second, 'void-669-4')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual(newer['id'], self._void_records(self.a2_actor)[0]['authority']['credential_id'])
        self.assertEqual([self.VOIDED] * 4, self._totals(self.a1_actor, self.alex, self.admin)
                          + self._totals(self.a2_actor, self.alex, self.admin))
        # Disabled, the agent writes nothing; enabled again with a new key, its earlier voids were
        # never gone, and the new key restores nothing: they simply still count.
        patched = self.request('PATCH', '/v1/agents/%s' % self.a2_id, {'enabled': False}, token=self.alex)
        self.assertEqual(200, patched.status, patched.data)
        self.assertEqual([self.VOIDED] * 4, self._totals(self.a1_actor, self.alex, self.admin)
                          + self._totals(self.a2_actor, self.alex, self.admin))
        patched = self.request('PATCH', '/v1/agents/%s' % self.a2_id, {'enabled': True}, token=self.alex)
        self.assertEqual(200, patched.status, patched.data)
        issued = self.request('POST', '/v1/agents/%s/credentials' % self.a2_id, {}, token=self.alex)
        self.assertEqual(201, issued.status, issued.data)
        self.assertEqual([self.VOIDED] * 4, self._totals(self.a1_actor, self.alex, self.admin)
                          + self._totals(self.a2_actor, self.alex, self.admin))
        # A new key adds nothing either: a second void record on the already-voided assessment leaves
        # the totals where they are.
        repeated = self._void(issued.data['credential']['secret'], self.a1_actor, target, 'void-669-5')
        self.assertEqual(201, repeated.status, repeated.data)
        self.assertEqual([self.VOIDED] * 4, self._totals(self.a1_actor, self.alex, self.admin)
                          + self._totals(self.a2_actor, self.alex, self.admin))

    def test_a_coordinators_void_by_role_keeps_its_validity_when_the_account_is_lowered_or_disabled(self):
        # Carol, a coordinator by role, voids Blair's assessment of a1's delivery: by standing, so
        # the evidence is her account and the project, with no credential; Blair, the assessor,
        # voiding his own record would need none.
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')
        target = self._assess(self.a1_actor, 'assess-669-role-1')
        done = self._void(self.carol, self.a1_actor, target, 'void-669-role-1')
        self.assertEqual(201, done.status, done.data)
        evidence = self._void_records(self.a1_actor)[0]['authority']
        self.assertEqual({'kind': 'role', 'holder': self.carol_id, 'credential_id': None, 'project': self.alpha},
                         self._standing(evidence))
        self.assertTrue(evidence['time'].endswith('Z'), evidence)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        # Lowered to a contributor: her NEXT void is refused, and the one she made stands.
        self._set_member(self.alex, self.alpha, self.carol_id, 'contributor')
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        refused = self._void(self.carol, self.a1_actor, target, 'void-669-role-2')
        self.assertEqual(403, refused.status, refused.data)
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        # Disabled: her session is refused (read by the superuser while it is), and the void she
        # made stands; enabled again, nothing changed for it either way.
        self._account(self.carol_id, disabled=True)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.admin))
        refused = self._void(self.carol, self.a1_actor, target, 'void-669-role-3')
        self.assertEqual(401, refused.status, refused.data)
        self._account(self.carol_id, disabled=False)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))

    def test_a_key_revoked_as_compromised_lists_the_void_made_with_it_and_an_operator_may_reverse_one(self):
        tid = self.deliveries[self.a1_actor][0]
        target = self._assess(self.a1_actor, 'assess-669-list-1')
        self._grant(self.a2_id, True)
        done = self._void(self.a2_secret, self.a1_actor, target, 'void-669-list-1')
        self.assertEqual(201, done.status, done.data)
        voided_at = self._void_records(self.a1_actor)[0]['authority']['time']
        # Revoked as compromised, with a time before the void: the void is listed for review, and
        # still counted.
        compromised = http_auth.now_iso(self.service._now() - 3600)
        revoked = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (self.a2_id, self.a2_credential),
                               {'compromised_at': compromised}, token=self.alex, key='revoke-669-list-2')
        self.assertIn(revoked.status, (200, 204), revoked.data)
        report = self._report(self.alex)
        self.assertEqual([{'void_comment_id': done.data['comment_id'], 'assessment_comment_id': target, 'task': tid,
                           'credential_id': self.a2_credential, 'agent_id': self.a2_id,
                           'compromised_at': compromised, 'voided_at': voided_at, 'reversed': False}],
                         report['listed_voids'])
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        # The operator's recorded un-void (the host's own mechanism, written on the task) reverses
        # it for every read the host's operators authorise: listed, reversed, no longer voided.
        task = self.backend._task(self.alpha, tid)
        rows = self.backend._score_rows(self.alpha)
        void_text = next(c['text'] for c in task['comments'] if c['id'] == done.data['comment_id'])
        payload = operator_void_payload(done.data['comment_id'], void_text, task=tid)
        written = []

        def run(argv):
            # The record lands after its target in native order: the host's clock, as the backend
            # writes its own comments, never a moment before the void it reverses.
            record = dict(id='comment_operator1', issue_id=tid, author='op-1', text=argv[3],
                          created_at=http_auth.now_iso(self.service._now()))
            task.setdefault('comments', []).append(record)
            written.append(argv)
            return json.dumps(record)

        with mock.patch.dict(os.environ, {'ORCHESTRA_OPERATORS': 'op-2'}):
            review_workflow.apply_void(rows, tid, 'op-1', payload, run, operator=True, operators=['op-1'])
            # The record is on the task; a host whose operators do not list its author still counts the void.
            self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
            self.assertFalse(self._report(self.alex)['listed_voids'][0]['reversed'])
            # Under operators who list its author, the one explicit reversal the model knows.
            os.environ['ORCHESTRA_OPERATORS'] = 'op-1'
            after = self._report(self.alex)
            self.assertEqual([self.ASSESSED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        self.assertTrue(after['listed_voids'][0]['reversed'])
        self.assertEqual(tid, written[0][2])

    def test_a_void_outlives_the_expiry_of_the_key_that_made_it(self):
        # The decision's second point, on the key's own lifetime: the key the void was made with
        # reaches its expiry, on the registry still and never revoked. The void it made stands.
        target = self._assess(self.a1_actor, 'assess-669-expire-1')
        self._grant(self.a2_id, True)
        done = self._void(self.a2_secret, self.a1_actor, target, 'void-669-expire-1')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual(self.a2_credential, self._void_records(self.a1_actor)[0]['authority']['credential_id'])
        key = self.service.state['credentials'][self.a2_credential]
        self.assertFalse(key.get('revoked'), key)
        # Both of the key's deadlines behind it: the stored expiry and the raw one an agent key
        # is issued with.
        key['expires_at'] = self.service._now() - 60
        key['agent_raw_expires_at'] = self.service._now() - 120
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))
        # The expired key writes nothing more ...
        expired = self._void(self.a2_secret, self.a1_actor, target, 'void-669-expire-2')
        self.assertEqual(401, expired.status, expired.data)
        # ... and a new key changes nothing: the void was never gone, and one more record on the
        # assessment already voided leaves the totals where they are.
        issued = self.request('POST', '/v1/agents/%s/credentials' % self.a2_id, {}, token=self.alex)
        self.assertEqual(201, issued.status, issued.data)
        again = self._void(issued.data['credential']['secret'], self.a1_actor, target, 'void-669-expire-3')
        self.assertEqual(201, again.status, again.data)
        self.assertEqual([self.VOIDED] * 2, self._totals(self.a1_actor, self.alex, self.admin))

    def _as_written_before_the_model(self, subject_actor, comment_id):
        """Turn the void record ``comment_id`` on ``subject_actor``'s lane into the shape a kit
        before the model wrote: no evidence on it, its bytes otherwise the kit's own."""
        record = next(c for c in self.backend._task(self.alpha, self.deliveries[subject_actor][0])['comments']
                      if c['id'] == comment_id)
        payload = json.loads(record['text'][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
        del payload[agent_scores.VOID_AUTHORITY_FIELD]
        record['text'] = agent_scores.SCORE_ASSESSMENT_VOID_PREFIX + canonical_bytes(payload).decode('utf-8')

    def test_a_void_written_before_the_model_is_judged_live_at_every_read(self):
        # A record of a kit before the model carries no evidence, and the fold judges its author's
        # standing live, as that kit did: a disabled owner, coordinator or superuser holds none,
        # and the void such a record made counts for nothing until the account stands again.
        self._set_member(self.alex, self.alpha, self.carol_id, 'coordinator')
        self._account(self.dave_id, superuser=True)
        target = self._assess(self.a1_actor, 'assess-669-legacy-1')
        written = []
        for who, name in ((self.alex, 'owner'), (self.carol, 'coordinator'), (self.dave, 'superuser')):
            done = self._void(who, self.a1_actor, target, 'void-669-legacy-' + name)
            self.assertEqual(201, done.status, done.data)
            written.append(done.data['comment_id'])
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.admin))
        for comment_id in written:
            self._as_written_before_the_model(self.a1_actor, comment_id)
        stored = [json.loads(c['text'][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
                  for c in self.backend._task(self.alpha, self.deliveries[self.a1_actor][0])['comments']
                  if c['id'] in written]
        self.assertEqual(3, len(stored))
        for payload in stored:
            self.assertEqual('void-claim-check', payload['operation'])
            self.assertNotIn(agent_scores.VOID_AUTHORITY_FIELD, payload)
        # Still written by three who hold ``coordinate`` now: folded.
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.admin))
        for uid in (self.alex_id, self.carol_id, self.dave_id):
            self._account(uid, disabled=True)
        # None of the three holds it any more: judged live, the records count for nothing.
        self.assertEqual([self.ASSESSED], self._totals(self.a1_actor, self.admin))
        # One of them standing again is enough for the record it made ...
        self._account(self.carol_id, disabled=False)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.admin))
        self._account(self.carol_id, disabled=True)
        self.assertEqual([self.ASSESSED], self._totals(self.a1_actor, self.admin))
        self._account(self.dave_id, disabled=False)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.admin))
        self._account(self.dave_id, disabled=True)
        self.assertEqual([self.ASSESSED], self._totals(self.a1_actor, self.admin))
        self._account(self.alex_id, disabled=False)
        self.assertEqual([self.VOIDED], self._totals(self.a1_actor, self.admin))

    def test_a_void_an_older_kit_wrote_with_a_grant_is_judged_live_through_the_grant(self):
        # The same rule for a record an older kit wrote with an agent's grant: no evidence on it,
        # so the read judges that grant live, as Slice 1 did -- the grant itself, the account's
        # role that caps it, and the key -- and the record is never rewritten.
        target = self._assess(self.a2_actor, 'assess-669-legacy-agent-1')
        self._set_member(self.alex, self.alpha, self.blair_id, 'coordinator')
        self._grant(self.b1_id, True)
        done = self._void(self.b1_secret, self.a2_actor, target, 'void-669-legacy-agent-1')
        self.assertEqual(201, done.status, done.data)
        self._as_written_before_the_model(self.a2_actor, done.data['comment_id'])
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))
        # The grant taken back, and given again.
        self._grant(self.b1_id, False)
        self.assertEqual([self.ASSESSED], self._totals(self.a2_actor, self.alex))
        self._grant(self.b1_id, True)
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))
        # The grant is capped by its account's live role: Blair lowered, the record counts for
        # nothing; Blair a coordinator again, it stands again.
        self._set_member(self.alex, self.alpha, self.blair_id, 'contributor')
        self.assertEqual([self.ASSESSED], self._totals(self.a2_actor, self.alex))
        self._set_member(self.alex, self.alpha, self.blair_id, 'coordinator')
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))
        # And bounded by the key: its raw deadline passed on the service's raw clock, the grant
        # is not in effect; the key live again, it is.
        key = next(c for c in self.service.state['credentials'].values()
                   if c.get('agent_id') == self.b1_id and not c.get('revoked'))
        key['agent_raw_expires_at'] = self.service._raw_now() - 60
        self.assertEqual([self.ASSESSED], self._totals(self.a2_actor, self.alex))
        key['agent_raw_expires_at'] = self.service._raw_now() + 3600
        self.assertEqual([self.VOIDED], self._totals(self.a2_actor, self.alex))

    def test_the_listing_names_the_own_lanes_alone_and_is_narrowed_with_the_answer(self):
        # Two voids of one assessment, each made with a granted agent's key: Alex's a2 and Blair's
        # b1, both keys then revoked as compromised before the voids. The listing follows the
        # lanes the caller may see: the owner and the superuser see both, Blair his own agent's
        # alone, and an answer narrowed after its read is narrowed in its listing too.
        target = self._assess(self.a1_actor, 'assess-669-own-1')
        self._grant(self.a2_id, True)
        # b1's grant needs Blair to be a coordinator of Alpha; he is a contributor again before
        # he reads, and the void b1 made stands.
        self._set_member(self.alex, self.alpha, self.blair_id, 'coordinator')
        self._grant(self.b1_id, True)
        b1_credential = next(cid for cid, c in self.service.state['credentials'].items()
                             if c.get('agent_id') == self.b1_id and not c.get('revoked'))
        voids = []
        for secret, name in ((self.a2_secret, 'a2'), (self.b1_secret, 'b1')):
            done = self._void(secret, self.a1_actor, target, 'void-669-own-' + name)
            self.assertEqual(201, done.status, done.data)
            voids.append(done.data['comment_id'])
        self._set_member(self.alex, self.alpha, self.blair_id, 'contributor')
        compromised = http_auth.now_iso(self.service._now() - 3600)
        for token, aid, cid, name in ((self.alex, self.a2_id, self.a2_credential, 'a2'),
                                      (self.blair, self.b1_id, b1_credential, 'b1')):
            revoked = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (aid, cid),
                                   {'compromised_at': compromised}, token=token,
                                   key='revoke-669-own-' + name)
            self.assertIn(revoked.status, (200, 204), revoked.data)

        def listed(report):
            return [entry['void_comment_id'] for entry in report['listed_voids']]

        self.assertEqual(sorted(voids), sorted(listed(self._report(self.admin))))
        self.assertEqual(sorted(voids), sorted(listed(self._report(self.alex))))
        # The lane filter names that lane's void alone (a lane is its agent's id).
        self.assertEqual([voids[0]], listed(self._report(self.admin, query='&lane=%s' % self.a2_id)))
        self.assertEqual([voids[1]], listed(self._report(self.admin, query='&lane=%s' % self.b1_id)))
        # Blair, a contributor: his own agent's void alone, under 'own'.
        own = self._report(self.blair)
        self.assertEqual('own', own['scope'])
        self.assertEqual([voids[1]], listed(own))
        # Alex reads under 'all' and is lowered to a contributor while the read runs: the answer
        # is 'own' over the own rows, and its listing is the own lanes' alone.

        def demote():
            with self.service.store.lock:
                self.service.state['memberships'][self.alpha][self.alex_id] = 'contributor'
        read = http_scores.ReviewR3Pins._during_read(self, lambda project_id: demote() if project_id == self.alpha else None)
        with read:
            narrowed = self.request('GET', '/v1/projects/%s/scores?days=30' % self.alpha, token=self.alex)
        self.assertEqual(200, narrowed.status, narrowed.data)
        self.assertEqual(('own', 'own'), (narrowed.data['scope'], narrowed.data['scope_basis']), narrowed.data)
        self.assertEqual([voids[0]], listed(narrowed.data))
        self.assertEqual([voids[0]], listed(self._report(self.alex)))


@http_scores.without_inherited_tests
class VoidValidityOnTheEndpointBackend(http_scores.ReviewR7Pins):
    """kittrial-5bb.669 over the web service on the endpoint backend: the evidence the endpoint
    writes, and the reversal the host's operators authorise, read through the real ``endpoint.py``."""

    def _pp_totals(self, lane_actor, token):
        res = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=token)
        self.assertEqual(200, res.status, res.data)
        totals = {r['actor']: r for r in res.data['by_lane']}[lane_actor]['honest_totals']
        return totals['claims_did_not_match'], totals['assessments_voided'], totals['unassessed_count']

    @http_scores.POSIX
    def test_a_coordinators_void_is_written_with_its_standing_and_an_operators_record_reverses_it(self):
        aid, actor, tid, target = self._pp()
        requests, tracker = self._endpoint_stack(self.backend._score_rows(self.PP))
        rt = self.tmp_path / 'rt'
        deployment = rt / 'deployment.private.json'
        # Carol, a coordinator of PP by role, voids Blair's assessment through the endpoint: the
        # record carries the standing the endpoint judged, under its own clock.
        done = self.request('POST', '/v1/projects/%s/tasks/%s/score-assessments' % (self.PP, tid), {
            'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'void-669-pp-1',
            'target_comment_id': target, 'reason': 'checked again by a coordinator',
        }, token=self.carol, key='void-669-pp-1')
        self.assertEqual(201, done.status, done.data)
        self.assertEqual(self.VOIDED, self._pp_totals(actor, self.alex))
        stored = next(json.loads(c['text'][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
                      for row in tracker.rows for c in row['comments'] if c['id'] == done.data['comment_id'])
        evidence = stored['authority']
        self.assertEqual(('role', self.carol_id, None, self.PP),
                         (evidence['kind'], evidence['holder'], evidence['credential_id'], evidence['project']))
        # The operator's un-void, written by the host's own mechanism on the tracker's rows, is read
        # by the service's scores only under a deployment that lists its author.
        void_text = next(c['text'] for row in tracker.rows for c in row['comments']
                         if c['id'] == done.data['comment_id'])
        payload = operator_void_payload(done.data['comment_id'], void_text, task=tid)
        # The command in the shape ``admin.py void-record`` runs it (``run_bd``: the project
        # directory, the sandbox flag, the operator, then the arguments), so the stub lands the
        # record on the task it names as it lands the service's own writes.
        written = review_workflow.apply_void(tracker.rows, tid, 'op-1', payload, lambda argv: tracker.run(
            ['bd', '--directory', str(rt), '--sandbox', '--actor', 'op-1'] + list(argv)).stdout,
            operator=True, operators=['op-1'])
        self.assertEqual((False, done.data['comment_id']), (written['reconciled'], written['target']))
        self.assertEqual(1, len([c for row in tracker.rows for c in row['comments']
                                 if c['text'].startswith(recovery.PREFIX)]))
        self.assertEqual(self.VOIDED, self._pp_totals(actor, self.alex))
        deployment.write_text(json.dumps({'password': 'x', 'operators': ['op-1']}), encoding='utf-8')
        after = self.request('GET', '/v1/projects/%s/scores?days=30' % self.PP, token=self.alex)
        self.assertEqual(200, after.status, after.data)
        honest = {r['actor']: r for r in after.data['by_lane']}[actor]['honest_totals']
        self.assertEqual(self.ASSESSED, (honest['claims_did_not_match'], honest['assessments_voided'],
                                         honest['unassessed_count']))
        self.assertEqual([], after.data['listed_voids'])


@http_scores.POSIX
@authority.without_inherited_tests
class VoidByAHostOperatorOnTheHostRoute(authority.ScoreWriteR8Pins):
    """kittrial-5bb.669 on the endpoint's HOST route: a server-side operator's void is written with the
    evidence of the host's own standing, under the host clock, and stands when the host's list moves on."""

    def host_void(self, body, actor):
        """``scores void`` on the host route, as the actor the caller declares itself."""
        return self.host(None, actor=actor, args=['void', body['task'], '@attachment:0'],
                         attachments={'0': {'flag': '--file', 'text': json.dumps(body)}},
                         operation_id='request-' + body['operation_id'])

    def test_an_operators_void_is_written_with_the_hosts_evidence_and_stands_after_the_list_moves_on(self):
        void = self.void_body(self.assess())
        written = lambda: [actor for actor, command in self.tracker.calls  # noqa: E731
                           if command[:2] == ['comments', 'add']]
        self.assertEqual(self.ASSESSED, self.host_totals(None))
        # Off the host's list the declared operator is anybody: refused, nothing written.
        with self.assertRaises(agent_scores.ScorePermissionError) as refused:
            self.host_void(void, 'op-1')
        self.assertIn('only the assessor or a coordinator', str(refused.exception))
        self.assertEqual(1, len(written()))
        self.deployment(operators=['op-1'])
        done = self.host_void(void, 'op-1')
        self.assertEqual(0, done['returncode'], done)
        stored = next(json.loads(c['text'][len(agent_scores.SCORE_ASSESSMENT_VOID_PREFIX):])
                      for row in self.tracker.rows for c in row['comments']
                      if c['id'] == json.loads(done['stdout'])['comment_id'])
        evidence = stored['authority']
        self.assertEqual(('operator', 'op-1', None, authority.PROJECT),
                         (evidence['kind'], evidence['holder'], evidence['credential_id'], evidence['project']))
        self.assertIsNotNone(agent_scores.moment(evidence['time']))
        self.assertEqual(self.VOIDED, self.host_totals(None))
        self.assertEqual(self.VOIDED, self.totals())
        # The host's list moves on: the void stands on its evidence, and the next write is refused.
        self.deployment()
        self.assertEqual(self.VOIDED, self.host_totals(None))
        with self.assertRaises(agent_scores.ScorePermissionError) as refused:
            self.host_void(dict(void, operation_id='void-669-host-2'), 'op-1')
        self.assertEqual(2, len(written()))


if __name__ == '__main__':
    unittest.main()
