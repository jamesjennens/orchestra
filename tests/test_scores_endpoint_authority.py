"""The endpoint's own reading of who a scores read under scope ``own`` folds (kittrial-5bb.650.4 Slice 1 r2).

In process, with a stub tracker in place of bd, on the harness of tests/test_endpoint_authority_block.py:

* the web service sends the own set it computed (``own_actors``) beside the lane scope. On r1 the
  endpoint folded whatever list the request carried, so a request could name lanes the service
  never decided on. The endpoint now takes that list only under a live ``read`` descriptor for
  this exact project (the service's verified web authority); a descriptor for another capability
  folds the caller's own lane alone;
* on the bound-key route the endpoint derives the own set itself from the project's session
  registry (every actor bound to the key's principal), and a caller-supplied list widens nothing;
  the ordinary client sends no list at all, and that read folds the whole principal too (r3,
  review item 1: on r2 the endpoint answered before consulting the registry unless a list was
  present);
* the service reads WHOLE reports (``full``) and merges them before paging, and gives each project
  read its remaining work budget (``budget_seconds``); a read that runs out stops before the fold
  and says so instead of answering late;
* a score WRITE as the web service sends it (Slice 1 r4 review, r5): the endpoint's web authority
  table takes any one of the three write standings the route chooses between for the two write
  forms, and a void by an agent holding a coordinator grant is written and honoured, the grant
  being judged live there too;
* a void by a caller who is not the assessor stands on the LIVE caller alone (Slice 1 r5 review,
  r6): the owner's worker credential voids by nobody's standing, on the write and in the fold,
  the standing of a disabled account is none, a grant is judged on the clock the descriptor
  carries, and the per-agent route's read folds the agent's lane alone; under kittrial-5bb.669
  the standing is judged at the WRITE alone and stored with the record as its evidence, so a
  grant taken back, an account lowered or a key lapsed since moves no score (the model itself is
  pinned in tests/test_void_validity_669.py);
* the two SHOULDs of Opus's r5 review that were tests alone (r7): the RAW clock of the fold is
  the one the descriptor carries (the endpoint's own where it carries none), and it is what
  judges an agent key's raw deadline, for a record of an older kit that carries no evidence;
  and a coordinator grant lives with the project, so an agent granted in another project alone
  has no standing in this one;
* the request's ``authority`` block is read on the web route alone, where the launch vouches
  for it (Opus's r6 review, r8): on the host route it names no void holder and carries no
  clock, so a caller's own block changes neither the write nor the fold;
* a score ASSESS reads the session registry only where its same-party rule needs it (r10,
  review item assess-still-eager): with a damaged registry the self rule still refuses an
  assessor's own delivery for that rule, and an assess of another lane's delivery is stopped
  by the registry, nothing written either way.

``endpoint.py`` imports fcntl, so the module is skipped where that import fails (Windows).
"""
import json
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import agent_scores
import http_authority
import review_workflow as rw
from requirements import canonical_bytes
from reserved_comments import SCORE_ASSESSMENT_VOID_PREFIX
from test_endpoint_authority_block import (
    AGENT, AUTHOR, CONTRIBUTOR, COORDINATOR, CREDENTIAL, EndpointHarness, OTHER_PROJECT, OWNER, PROJECT, Tracker,
    _Completed, agent_block, session_block,
)
from test_key_principals import MINE, OTHER, write_registry

try:
    import endpoint
except ImportError:                                   # fcntl: the endpoint is POSIX only
    endpoint = None

POSIX = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
MINE_ACTOR, SIBLING_ACTOR, OTHER_ACTOR = ('session-%s' % uuid.UUID(int=number) for number in (1001, 1002, 1003))
LANES = (AUTHOR, COORDINATOR, CONTRIBUTOR, AGENT, MINE_ACTOR, SIBLING_ACTOR, OTHER_ACTOR)


def contribution(task, operation):
    return dict(schema_version=1, operation='contribute', operation_id=operation, task=task, previous=None,
                repository='ssh://git/example', commit='a' * 40, base_commit='b' * 40,
                delivery=dict(kind='bundle', path='server:/rev.bundle', sha256='c' * 64),
                summary='Contribution %s' % operation, supersedes=None)


class ScoresTracker(Tracker):
    """The stub tracker with one closed task per lane, each delivered by its own lane."""

    def __init__(self, lanes=LANES):
        super().__init__()
        self.rows = []
        for index, lane in enumerate(lanes):
            tid = 'task-%d' % index
            operation = 'send-%d' % index
            self.rows.append(dict(
                id=tid, title='Task %d' % index, issue_type='task', status='closed', assignee=lane, labels=[],
                comments=[dict(id='%s-delivery' % tid, author=lane, created_at='2026-09-16T00:00:00Z',
                               text=rw.PREFIX + canonical_bytes(contribution(tid, operation)).decode())],
                created_by='someone', created_at='2026-09-15T00:00:00Z'))

    def run(self, command, env=None, **options):
        rest = list(command[command.index('--sandbox') + 1:])
        actor = None
        if rest[:1] == ['--actor']:
            actor, rest = rest[1], rest[2:]
        if rest[:2] == ['export', '--all']:
            self.calls.append((actor, rest))
            return _Completed(''.join(json.dumps(row) + '\n' for row in self.rows))
        return super().run(command, env, **options)


class WriteTracker(ScoresTracker):
    """The scores stub with a ``comments add`` that lands on the task it names (Slice 1 r4 review, r5).

    ``Tracker.run`` appends every comment to its one base task; these rows are not that one, so
    an assessment written there would be visible neither to the void of it nor to any fold.
    """

    def __init__(self, lanes=LANES):
        super().__init__(lanes)
        self.written = 0

    def run(self, command, env=None, **options):
        rest = list(command[command.index('--sandbox') + 1:])
        actor = None
        if rest[:1] == ['--actor']:
            actor, rest = rest[1], rest[2:]
        if rest[:2] != ['comments', 'add']:
            return super().run(command, env, **options)
        self.calls.append((actor, rest))
        self.written += 1
        cid = 'comment-%d' % self.written
        row = next(row for row in self.rows if row['id'] == rest[2])
        row['comments'].append(dict(id=cid, author=actor, created_at='2026-09-17T00:00:00Z', text=rest[3]))
        return _Completed(json.dumps(dict(id=cid)))


class ScoresEndpointHarness(EndpointHarness):
    """The endpoint harness with the stub tracker of the scores tests in place of bd."""

    TRACKER = ScoresTracker

    def setUp(self):
        super().setUp()
        self.tracker = self.TRACKER()
        for target in (endpoint.native, endpoint.subprocess):
            patcher = mock.patch.object(target, 'run', self.tracker.run)
            patcher.start()
            self.addCleanup(patcher.stop)

    def scores(self, actor, block, **fields):
        """A scores read as the web service sends it: the answer envelope of the endpoint."""
        key_principal = fields.pop('key_principal', None)
        request = dict(project=PROJECT, actor=actor, action='scores', args=['--days', 'all', '--limit', '100'])
        request.update(fields)
        if block is None:
            return endpoint.execute(self.root, request, key_principal=key_principal)
        return self.web(request, block)


class ScoresEndpointAuthorityTests(ScoresEndpointHarness):

    def lanes_of(self, answer):
        self.assertEqual(0, answer.get('returncode'), answer)
        report = json.loads(answer['stdout'])
        self.assertEqual('own', report['scope'])
        return {row['actor'] for row in report['by_lane']}

    @POSIX
    def test_a_bound_key_folds_the_lanes_bound_to_its_principal_whatever_the_request_lists(self):
        mine = dict(request_id=str(uuid.UUID(int=1)), actor=MINE_ACTOR, name='mine', created_at='2026-01-01T00:00:00+00:00')
        sibling = dict(request_id=str(uuid.UUID(int=2)), actor=SIBLING_ACTOR, name='sibling',
                       created_at='2026-01-01T00:00:00+00:00')
        other = dict(request_id=str(uuid.UUID(int=3)), actor=OTHER_ACTOR, name='other', created_at='2026-01-01T00:00:00+00:00')
        write_registry(self.root / 'projects' / PROJECT, [mine, sibling, other],
                       owners={MINE_ACTOR: MINE, SIBLING_ACTOR: MINE, OTHER_ACTOR: OTHER})
        # The request names the lane bound to ANOTHER principal: it is never folded.
        answer = self.scores(MINE_ACTOR, None, key_principal=MINE, lanes_scope='own', own_actors=[OTHER_ACTOR])
        self.assertEqual({MINE_ACTOR, SIBLING_ACTOR}, self.lanes_of(answer))

    @POSIX
    def test_the_ordinary_cli_read_folds_every_lane_bound_to_the_key_principal(self):
        # The ordinary client sends no own list at all (client.py builds the request from the
        # command line only). On r2 the endpoint answered before consulting the registry unless
        # a list was present, so the ordinary read folded the active lane alone while a request
        # carrying an empty list folded the whole principal (Slice 1 r2 review, item 1).
        mine = dict(request_id=str(uuid.UUID(int=1)), actor=MINE_ACTOR, name='mine', created_at='2026-01-01T00:00:00+00:00')
        sibling = dict(request_id=str(uuid.UUID(int=2)), actor=SIBLING_ACTOR, name='sibling',
                       created_at='2026-01-01T00:00:00+00:00')
        write_registry(self.root / 'projects' / PROJECT, [mine, sibling], owners={MINE_ACTOR: MINE, SIBLING_ACTOR: MINE})
        ordinary = self.scores(MINE_ACTOR, None, key_principal=MINE, lanes_scope='own')
        self.assertEqual({MINE_ACTOR, SIBLING_ACTOR}, self.lanes_of(ordinary))
        empty_list = self.scores(MINE_ACTOR, None, key_principal=MINE, lanes_scope='own', own_actors=[])
        self.assertEqual({MINE_ACTOR, SIBLING_ACTOR}, self.lanes_of(empty_list))
        # The registry, not the request, is the source: a list naming another principal's lane
        # folds nothing of it, list or no list. (A damaged registry is not read at all: a bound
        # key is refused by its rule before any action runs, key_principal_refusal.)
        other = dict(request_id=str(uuid.UUID(int=3)), actor=OTHER_ACTOR, name='other', created_at='2026-01-01T00:00:00+00:00')
        write_registry(self.root / 'projects' / PROJECT, [mine, sibling, other],
                       owners={MINE_ACTOR: MINE, SIBLING_ACTOR: MINE, OTHER_ACTOR: OTHER})
        listed = self.scores(MINE_ACTOR, None, key_principal=MINE, lanes_scope='own', own_actors=[OTHER_ACTOR])
        self.assertEqual({MINE_ACTOR, SIBLING_ACTOR}, self.lanes_of(listed))

    @POSIX
    def test_the_web_routes_own_set_is_taken_only_under_a_verified_read_descriptor(self):
        # A live read descriptor for this project: the service's own set is the fold (the
        # owner's registered agent's lane is counted for the owner's own read).
        answer = self.scores(OWNER, session_block(OWNER, 'read'), lanes_scope='own', own_actors=[OWNER, AGENT])
        self.assertEqual({AGENT}, self.lanes_of(answer))
        # The web authority table names `read` for scores (r1 had no entry and refused every
        # web scores read): a descriptor for another capability, or for another project, is
        # refused before anything is read.
        del self.tracker.calls[:]
        for block in (session_block(OWNER, 'tasks.write'), session_block(OWNER, 'read', project='pq')):
            refused = self.scores(OWNER, block, lanes_scope='own', own_actors=[OWNER, AGENT])
            self.assertEqual((126, 403), (refused.get('returncode'), refused.get('authority_status')), refused)
        self.assertEqual([], self.tracker.calls)
        # A request with no descriptor at all (the host route) folds nothing a caller lists.
        request = dict(project=PROJECT, actor='legacy-name', action='scores', args=['--days', 'all', '--limit', '100'],
                       lanes_scope='own', own_actors=[AGENT])
        answer = endpoint.execute(self.root, request, authority_config=self.config)
        self.assertEqual(set(), self.lanes_of(answer))

    @POSIX
    def test_a_whole_report_read_and_a_spent_budget_are_answered_as_sent(self):
        # ``full``: the service merges whole reports before paging, so --limit pages nothing.
        answer = self.scores(OWNER, session_block(OWNER, 'read'), lanes_scope='all', full=True)
        self.assertEqual(0, answer.get('returncode'), answer)
        report = json.loads(answer['stdout'])
        self.assertEqual(set(LANES), {row['actor'] for row in report['by_lane']})
        self.assertEqual(len(LANES), len(report['by_lane_model']))
        self.assertEqual({'limit': None, 'offset': 0, 'total_lanes': len(LANES), 'total_lane_models': len(LANES),
                          'total_models': 1, 'truncated': False}, report['pagination'])
        # Without ``full`` the same read is one page, as before.
        paged = json.loads(self.scores(OWNER, session_block(OWNER, 'read'), lanes_scope='all',
                                       args=['--days', 'all', '--limit', '1'])['stdout'])
        self.assertEqual(1, len(paged['by_lane']))
        self.assertTrue(paged['pagination']['truncated'])
        # ``budget_seconds``: a read whose budget is already gone stops before the fold and says so.
        answer = self.scores(OWNER, session_block(OWNER, 'read'), lanes_scope='all', budget_seconds=-1)
        self.assertEqual(0, answer.get('returncode'), answer)
        stopped = json.loads(answer['stdout'])
        self.assertIs(stopped.get('budget_exceeded'), True)
        self.assertEqual(PROJECT, stopped.get('project'))


SCORE_WRITE_STANDINGS = 'any of coordinate, reviews.approve, reviews.write'


@POSIX
class ScoreWriteAuthorityTests(ScoresEndpointHarness):
    """A score write through the endpoint, as the web service sends it (Slice 1 r4 review, r5).

    On r4 the web authority table named for ``scores`` the read alone, so the endpoint refused
    every score write the service sent (its descriptor names one of the three write standings
    the route chooses between), by whomsoever it was; and the endpoint's own may-void set held
    no holder of a coordinator grant, so a granted agent's void could not have been honoured
    there either.
    """

    TRACKER = WriteTracker

    #: The author's lane (task 0) with its one assessment standing, and with it voided.
    ASSESSED, VOIDED = (2, 0, 0), (0, 1, 1)

    def setUp(self):
        super().setUp()
        self.grant()

    def write(self, operation, body, block, actor):
        """``scores assess|void`` as the web service sends it: the answer envelope."""
        request = dict(project=PROJECT, actor=actor, action='scores',
                       args=[operation, body['task'], '@attachment:0'],
                       attachments={'0': {'flag': '--file', 'text': json.dumps(body)}},
                       operation_id='request-' + body['operation_id'])
        return self.web(request, block)

    def assess(self, operation='assess-1'):
        """A coordinator records 0 held and 2 refuted on the author's delivery: the comment's id."""
        body = dict(schema_version=1, operation='record-claim-check', operation_id=operation, task='task-0',
                    subject_actor=AUTHOR, subject_comment_id='task-0-delivery', subject_role='builder',
                    claims_held=0, claims_refuted=2)
        written = self.write('assess', body, session_block(COORDINATOR, http_authority.CAP_REVIEWS), COORDINATOR)
        self.assertEqual(0, written['returncode'], written)
        return json.loads(written['stdout'])['comment_id']

    def void_body(self, target, operation='void-1'):
        return dict(schema_version=1, operation='void-claim-check', operation_id=operation, task='task-0',
                    target_comment_id=target, reason='checked again by a coordinator')

    def totals(self):
        """The author's lane as the owner reads the whole project: (did not match, voided, unassessed)."""
        answer = self.scores(OWNER, session_block(OWNER, 'read'), lanes_scope='all')
        self.assertEqual(0, answer.get('returncode'), answer)
        report = json.loads(answer['stdout'])
        totals = {row['actor']: row for row in report['by_lane']}[AUTHOR]['honest_totals']
        return totals['claims_did_not_match'], totals['assessments_voided'], totals['unassessed_count']

    def test_a_granted_agents_void_is_written_with_its_evidence_and_the_grant_is_judged_live_at_the_write(self):
        void = self.void_body(self.assess())
        self.assertEqual(self.ASSESSED, self.totals())
        # The service asks for the first write standing the agent holds (reviews.write here).
        written = self.write('void', void, agent_block(http_authority.CAP_REVIEWS), AGENT)
        self.assertEqual(0, written['returncode'], written)
        self.assertEqual(self.VOIDED, self.totals())
        # The grant taken back: the void stands, its evidence fixed when it was written
        # (kittrial-5bb.669: the grant through that very credential is on the record), and the
        # action itself refuses a new one (the descriptor still names a standing the credential
        # holds).
        self.state['coordinator_grants'] = {}
        self.save()
        self.assertEqual(self.VOIDED, self.totals())
        written_comments = [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']]
        # The action refuses it, as the endpoint's process reports it (``ScorePermissionError: ...``
        # on stderr, which the service answers as a 403): raised here, where it runs in process.
        with self.assertRaises(agent_scores.ScorePermissionError) as refused:
            self.write('void', dict(void, operation_id='void-2'), agent_block(http_authority.CAP_REVIEWS), AGENT)
        self.assertIn('only the assessor or a coordinator', str(refused.exception))
        self.assertEqual(written_comments,
                         [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']])
        self.grant()
        self.assertEqual(self.VOIDED, self.totals())
        # The grant is capped by its owner's live role at the WRITE: the owner of the agent
        # lowered to a contributor, the next void confers nothing; the one made stands.
        self.state['memberships'][PROJECT][COORDINATOR] = 'contributor'
        self.save()
        self.assertEqual(self.VOIDED, self.totals())
        with self.assertRaises(agent_scores.ScorePermissionError) as refused:
            self.write('void', dict(void, operation_id='void-3'), agent_block(http_authority.CAP_REVIEWS), AGENT)
        self.assertIn('only the assessor or a coordinator', str(refused.exception))
        self.state['memberships'][PROJECT][COORDINATOR] = 'coordinator'
        self.save()
        self.assertEqual(self.VOIDED, self.totals())
        self.assertEqual(written_comments,
                         [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']])

    def test_the_write_forms_take_any_one_of_the_three_standings_and_never_the_read(self):
        void = self.void_body(self.assess())
        for index, standing in enumerate((http_authority.CAP_REVIEWS, http_authority.CAP_COORDINATE,
                                          http_authority.CAP_APPROVE)):
            with self.subTest(standing=standing):
                written = self.write('void', dict(void, operation_id='void-%d' % index),
                                     session_block(OWNER, standing), OWNER)
                self.assertEqual(0, written['returncode'], written)
        self.assertEqual(self.VOIDED, self.totals())
        refused = self.write('void', dict(void, operation_id='void-read'), session_block(OWNER, 'read'), OWNER)
        self.assertEqual((126, 403), (refused.get('returncode'), refused.get('authority_status')), refused)
        self.assertIn('needs (%s)' % SCORE_WRITE_STANDINGS, refused['stderr'])
        # An assessment likewise: a coordinator by role writes one under its reviews.write, and
        # a read descriptor writes nothing.
        refused = self.write('assess', dict(schema_version=1, operation='record-claim-check',
                                            operation_id='assess-read', task='task-0', subject_actor=AUTHOR,
                                            subject_comment_id='task-0-delivery', subject_role='builder',
                                            claims_held=0, claims_refuted=2),
                             session_block(COORDINATOR, 'read'), COORDINATOR)
        self.assertEqual((126, 403), (refused.get('returncode'), refused.get('authority_status')), refused)
        self.assertIn('needs (%s)' % SCORE_WRITE_STANDINGS, refused['stderr'])

    def test_an_assess_the_self_rule_refuses_is_refused_for_that_rule_with_a_damaged_registry(self):
        # kittrial-5bb.650.4 r10 (review item assess-still-eager): the scores-assess path handed
        # execute_assessment owners=score_owners(), so the registry was read before the refusals
        # that need none of it, and r9's lazy reader made no difference on this path. With a
        # damaged registry a coordinator's assess of their own delivery is refused for that rule,
        # not for the registry, and nothing is written; an assess that does need the registry (of
        # another lane's delivery) is stopped by it, nothing written; with the registry readable
        # again it is written. With the eager call restored (M1) the registry error comes first
        # and this pin fails.
        registry = self.root / 'projects' / PROJECT
        write_registry(registry, damaged='{ this is not JSON')
        own = dict(schema_version=1, operation='record-claim-check', operation_id='assess-own', task='task-1',
                   subject_actor=COORDINATOR, subject_comment_id='task-1-delivery', subject_role='builder',
                   claims_held=0, claims_refuted=2)
        with self.assertRaises(agent_scores.ScorePermissionError) as refused:
            self.write('assess', own, session_block(COORDINATOR, http_authority.CAP_REVIEWS), COORDINATOR)
        self.assertIn('Nobody scores their own work', str(refused.exception))
        self.assertEqual(0, self.tracker.written)
        with self.assertRaises(ValueError) as stopped:
            self.assess()
        self.assertIn('session registry cannot be read', str(stopped.exception))
        self.assertEqual(0, self.tracker.written)
        write_registry(registry)
        self.assess()
        self.assertEqual([(COORDINATOR, 'task-0')],
                         [(actor, command[2]) for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']])


def without_inherited_tests(cls):
    """A pin class that borrows an older one's fixture does not run its tests a second time."""
    for name in dir(cls):
        if name.startswith('test_') and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


#: A superuser of the state, no member of the project.
SUPER = 'usr_00000000000000b1'


@POSIX
@without_inherited_tests
class ScoreWriteR6Pins(ScoreWriteAuthorityTests):
    """A score read and write through the endpoint, as the web service sends it (Slice 1 r5 review, r6).

    On r5 the endpoint's may-void set for a WRITE named every owner, coordinator and superuser of
    the project by role (whatever the state of the account) and the request's actor under a
    verified web authority, and names were compared as parties: the owner's worker credential,
    which writes under the owner's account id (under a label, or without one), voided another
    party's assessment; a void record authored under the owner's label folded as the owner's; the
    standing of a disabled account held; and a coordinator grant was judged on the endpoint's own
    clock, not the one the request's descriptor carries.
    """

    def setUp(self):
        super().setUp()
        self.state['users'][SUPER] = {'id': SUPER, 'disabled': False, 'superuser': True}
        self.save()

    def worker(self, cid, actor):
        """A worker credential the owner issued for this project, writing under ``actor`` or under
        the owner's own account id, and its live ``reviews.write`` descriptor."""
        self.state['credentials'][cid] = {'id': cid, 'user_id': OWNER, 'project_id': PROJECT, 'label': 'worker',
                                          'scopes': ['read', 'reviews'], 'actor': actor, 'revoked': False,
                                          'expires_at': time.time() + 3600}
        self.save()
        return {'via': 'credential', 'user_id': OWNER, 'credential_id': cid, 'session_hash': None,
                'project': PROJECT, 'capability': http_authority.CAP_REVIEWS, 'now': time.time() + 5}

    def totals_under(self, actor, block):
        """The author's lane as ``actor`` reads the whole project: (did not match, voided, unassessed)."""
        answer = self.scores(actor, block, lanes_scope='all')
        self.assertEqual(0, answer.get('returncode'), answer)
        report = json.loads(answer['stdout'])
        totals = {row['actor']: row for row in report['by_lane']}[AUTHOR]['honest_totals']
        return totals['claims_did_not_match'], totals['assessments_voided'], totals['unassessed_count']

    def plant_void(self, cid, author, void):
        """A void record already on the tracker, authored by ``author`` (as a write of an older kit left it)."""
        self.tracker.rows[0]['comments'].append(dict(
            id=cid, author=author, created_at='2026-09-18T00:00:00Z',
            text=SCORE_ASSESSMENT_VOID_PREFIX + canonical_bytes(dict(void, operation_id=cid)).decode('utf-8')))

    def test_a_workers_credential_voids_by_no_issuers_standing_and_no_request_actor_is_credited(self):
        # MUST-1, the endpoint's write. r5 credited the owner by role and compared the names as
        # parties, so both of the owner's worker credentials stood as the owner, and it credited
        # the request's actor itself under a verified web authority.
        void = self.void_body(self.assess())
        self.assertEqual(self.ASSESSED, self.totals())
        written_comments = [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']]
        labelled, plain = self.worker('cred_worker_labelled', OWNER + '/worker1'), self.worker('cred_worker_plain', None)
        for index, (block, actor) in enumerate(((labelled, OWNER + '/worker1'), (plain, OWNER),
                                                (session_block(OWNER, http_authority.CAP_REVIEWS), OWNER + '/evil'))):
            with self.subTest(actor=actor):
                # The action refuses it, as the endpoint's process reports it (``ScorePermissionError: ...``
                # on stderr, which the service answers as a 403): raised here, where it runs in process.
                with self.assertRaises(agent_scores.ScorePermissionError) as refused:
                    self.write('void', dict(void, operation_id='void-r6-%d' % index), block, actor)
                self.assertIn('only the assessor or a coordinator', str(refused.exception))
        self.assertEqual(written_comments,
                         [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']])
        self.assertEqual(self.ASSESSED, self.totals())
        # The owner's own session voids it.
        written = self.write('void', dict(void, operation_id='void-r6-owner'),
                             session_block(OWNER, http_authority.CAP_REVIEWS), OWNER)
        self.assertEqual(0, written['returncode'], written)
        self.assertEqual(self.VOIDED, self.totals())

    def test_a_void_record_under_an_accounts_label_folds_as_nobody(self):
        # MUST-1, the endpoint's fold. A record whose author is the owner's account id under a label
        # was written by a worker credential of the owner's, never by the owner: r5 read it as the
        # owner's own.
        void = self.void_body(self.assess())
        self.plant_void('planted-r6-label', OWNER + '/worker1', void)
        self.assertEqual(self.ASSESSED, self.totals())
        self.plant_void('planted-r6-owner', OWNER, void)
        self.assertEqual(self.VOIDED, self.totals())

    def assess_as(self, actor, block, operation):
        """A party other than the fixture's coordinator records the assessment (0 held, 2 refuted):
        the comment's id. So none of the three void authors below retires its own."""
        body = dict(schema_version=1, operation='record-claim-check', operation_id=operation, task='task-0',
                    subject_actor=AUTHOR, subject_comment_id='task-0-delivery', subject_role='builder',
                    claims_held=0, claims_refuted=2)
        written = self.write('assess', body, block, actor)
        self.assertEqual(0, written['returncode'], written)
        return json.loads(written['stdout'])['comment_id']

    def test_a_disabled_owner_coordinator_or_superuser_has_no_standing_to_void(self):
        # SHOULD (r5 review). The record here is one an older kit wrote, with no evidence on it,
        # so its standing is judged live at each read, as the service judges it now
        # (kittrial-5bb.669 keeps that for such a record; a record written with its evidence
        # keeps the validity it had when it was made, ``test_void_validity_669``).
        # The assessment is the contributor's: each of the three voids another party's assessment,
        # by the coordinator standing alone (the assessor's own retirement of its own record is
        # not a standing the project lends, and is not what the review names).
        void = self.void_body(self.assess_as(CONTRIBUTOR, session_block(CONTRIBUTOR, http_authority.CAP_REVIEWS),
                                             'assess-r6-standing'))
        self.plant_void('planted-r6-standing', OWNER, void)
        planted = self.tracker.rows[0]['comments'][-1]
        for author, reader in ((OWNER, COORDINATOR), (COORDINATOR, OWNER), (SUPER, OWNER)):
            with self.subTest(author=author):
                planted['author'] = author
                self.assertEqual(self.VOIDED, self.totals_under(reader, session_block(reader, 'read')))
                try:
                    self.state['users'][author]['disabled'] = True
                    self.save()
                    self.assertEqual(self.ASSESSED, self.totals_under(reader, session_block(reader, 'read')))
                finally:
                    self.state['users'][author]['disabled'] = False
                    self.save()
                self.assertEqual(self.VOIDED, self.totals_under(reader, session_block(reader, 'read')))

    def test_a_grant_is_judged_on_the_clock_the_descriptor_carries(self):
        # SHOULD (r5 review). r5 judged a coordinator grant on the endpoint's own wall clock, so a
        # grant whose agent credential lapsed on the service's clock (the one the descriptor names,
        # the clock every other decision there is taken on) still voided at the endpoint. The WRITE
        # is judged on that clock; the void it wrote stands on every clock after (kittrial-5bb.669).
        void = self.void_body(self.assess())
        written = self.write('void', void, agent_block(http_authority.CAP_REVIEWS), AGENT)
        self.assertEqual(0, written['returncode'], written)
        self.assertEqual(self.VOIDED, self.totals())
        moment = self.state['credentials'][CREDENTIAL]['expires_at'] - 3600
        self.state['credentials'][CREDENTIAL]['expires_at'] = moment + 600
        self.save()
        written_comments = [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']]
        # On the descriptor's clock the agent's credential has lapsed and its owner's session has
        # not: the grant is in effect no longer there, so a void sent on that clock is refused
        # before anything is written ...
        late = dict(session_block(OWNER, 'read'), now=moment + 700)
        refused = self.write('void', dict(void, operation_id='void-late'),
                             dict(agent_block(http_authority.CAP_REVIEWS), now=moment + 700), AGENT)
        self.assertEqual(126, refused.get('returncode'), refused)
        self.assertEqual(written_comments,
                         [actor for actor, command in self.tracker.calls if command[:2] == ['comments', 'add']])
        # ... and the void made while the key was live stands, on that clock and on the clock of
        # now: a key's lifetime moves no score.
        self.assertEqual(self.VOIDED, self.totals_under(OWNER, late))
        self.assertEqual(self.VOIDED, self.totals())

    def test_the_per_agent_read_folds_the_agents_lane_alone_under_the_callers_own_actor(self):
        # MUST-2 (r5 review), the endpoint's half. The per-agent route's read names the caller's
        # own actor (the agent's is not the account the descriptor names, and is refused), the
        # agent's lane, and the agent's lane alone in the own set: r5 added the request's actor
        # to that set, so the caller's own lane was folded into the agent's board.
        refused = self.scores(AGENT, session_block(COORDINATOR, 'read'), lanes_scope='own', own_actors=[AGENT])
        self.assertEqual((126, 403), (refused.get('returncode'), refused.get('authority_status')), refused)
        answer = self.scores(COORDINATOR, session_block(COORDINATOR, 'read'), lanes_scope='own',
                             own_actors=[AGENT], full=True)
        self.assertEqual(0, answer.get('returncode'), answer)
        report = json.loads(answer['stdout'])
        self.assertEqual([AGENT], [row['actor'] for row in report['by_lane']])
        self.assertEqual([AGENT], [row['actor'] for row in report['by_lane_model']])
        self.assertEqual((1, 1), (report['pagination']['total_lanes'], report['pagination']['total_lane_models']))


@POSIX
@without_inherited_tests
class ScoreWriteR7Pins(ScoreWriteR6Pins):
    """A score read and write through the endpoint, as the web service sends it (Opus's r5 review, r7).

    Two SHOULDs of that review were tests alone, and r6 pinned neither here:

    * an agent key carries two deadlines, its stored expiry on the service's monotone clock and
      ``agent_raw_expires_at`` on the raw host clock. r6's pin moved the stored expiry alone and
      the fixture's key carried no raw deadline, so which RAW clock the fold judged on -- the one
      the descriptor carries, the endpoint's own where it carries none -- could have been any;
    * a coordinator grant lives with the project: an agent granted in another project alone has
      no standing in this one, by the write and in the fold.
    """

    def test_the_raw_clock_the_descriptor_carries_judges_an_agent_keys_raw_deadline(self):
        # The void a live key wrote stands on every clock after (kittrial-5bb.669: a key's deadline
        # moves no score, only the next write), its evidence dated by the clock its descriptor
        # carried at the write. A record of an older kit, with no evidence on it, is still judged
        # by the fold on the RAW clock the descriptor carries (r7's SHOULD), and on the endpoint's
        # own host clock where it carries none.
        void = self.void_body(self.assess())
        moment = float(int(time.time()))
        written = self.write('void', void, dict(agent_block(http_authority.CAP_REVIEWS), now=moment + 100, raw_now=moment + 100), AGENT)
        self.assertEqual(0, written['returncode'], written)
        record = next(c for row in self.tracker.rows for c in row['comments']
                      if c['id'] == json.loads(written['stdout'])['comment_id'])
        evidence = json.loads(record['text'][len(SCORE_ASSESSMENT_VOID_PREFIX):])['authority']
        self.assertEqual(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(moment + 100)), evidence['time'])
        key = self.state['credentials'][CREDENTIAL]
        key['expires_at'] = moment + 3600               # on the expiry clock
        key['agent_raw_expires_at'] = moment + 1800     # on the raw one, as an agent key is issued
        self.save()

        def owner(**clocks):
            return dict(session_block(OWNER, 'read'), **clocks)

        # Both clocks short of their deadlines: the void is folded.
        self.assertEqual(self.VOIDED, self.totals_under(OWNER, owner(now=moment + 100, raw_now=moment + 100)))
        # The raw clock the descriptor carries is past the key's raw deadline, its expiry clock
        # short of the stored expiry: the key has lapsed on the clock the service sent, and the
        # void the live key wrote stands.
        lapsed = owner(now=moment + 100, raw_now=moment + 1900)
        self.assertEqual(self.VOIDED, self.totals_under(OWNER, lapsed))
        # The same record as an older kit left it, with no evidence on it, is judged live on that
        # clock: the grant is not in effect there, and the record counts for nothing ...
        self.tracker.rows[0]['comments'].remove(record)
        self.plant_void('planted-r7-legacy', AGENT, void)
        self.assertEqual(self.ASSESSED, self.totals_under(OWNER, lapsed))
        # ... while a descriptor that carries no raw clock (the one the service sends for a scores
        # read, ``ApiHandler.scores_read``) has the endpoint judge the raw deadline on its own host
        # clock, where the key is live ...
        self.assertEqual(self.VOIDED, self.totals_under(OWNER, owner(now=moment + 100)))
        # ... until that clock has passed it too.
        key['agent_raw_expires_at'] = moment - 3600
        self.save()
        self.assertEqual(self.ASSESSED, self.totals_under(OWNER, owner(now=moment + 100)))

    def test_a_grant_in_another_project_alone_gives_no_standing_in_this_one(self):
        # The agent is enabled and in both projects, its owner a coordinator in both; the grant is
        # on record in the other project alone, where it is in effect.
        void = self.void_body(self.assess())
        grant = {'granted_by': OWNER, 'granted_at': '2026-10-10T00:00:00Z'}
        self.state['coordinator_grants'] = {OTHER_PROJECT: {AGENT: grant}}
        self.save()
        self.assertTrue(http_authority.agent_grant_effective(
            self.state, AGENT, OTHER_PROJECT, time.time(), time.time()))
        # The write is refused, as the endpoint's process reports it (``ScorePermissionError: ...``
        # on stderr, which the service answers as a 403): raised here, where it runs in process.
        with self.assertRaises(agent_scores.ScorePermissionError) as refused:
            self.write('void', void, agent_block(http_authority.CAP_REVIEWS), AGENT)
        self.assertIn('only the assessor or a coordinator', str(refused.exception))
        # The fold: a void record of the agent's on this project's tracker, as a write of an older
        # kit left it, is honoured by no read here.
        self.plant_void('planted-r7-other-project', AGENT, void)
        self.assertEqual(self.ASSESSED, self.totals())
        # Granted in this project as well, the same record stands ...
        self.state['coordinator_grants'][PROJECT] = {AGENT: dict(grant)}
        self.save()
        self.assertEqual(self.VOIDED, self.totals())
        # ... and stops the moment the grant is taken back here, the other project's untouched.
        del self.state['coordinator_grants'][PROJECT]
        self.save()
        self.assertEqual(self.ASSESSED, self.totals())


@POSIX
@without_inherited_tests
class ScoreWriteR8Pins(ScoreWriteR7Pins):
    """A score write and read on the endpoint's HOST route (Opus's r6 review, r8).

    The endpoint read the request's own ``authority`` block on every route. On the host route
    (the endpoint launched without ``--authority-store``: the request is the SSH caller's, byte
    for byte, no launch authority checks that block, and nothing else in the kit takes it for
    anything there) scores alone let the block name the void holder and carry the fold's clock.
    """

    #: A session actor of the host route: no HTTP id shape, no bound key, no standing of its own.
    HOST_LANE = 'host-lane'

    def save(self):
        """The state in the service's store and in the installation's default one, which the host
        route reads (``http-state.json`` beside the projects)."""
        super().save()
        (self.root / 'http-state.json').write_text(json.dumps(self.state), encoding='utf-8')

    def host(self, block, **fields):
        """A scores request on the host route: no launch authority, the block as the caller wrote it."""
        request = dict(project=PROJECT, actor=self.HOST_LANE, action='scores', args=['--days', 'all', '--limit', '100'])
        request.update(fields)
        if block is not None:
            request['authority'] = block
        return endpoint.execute(self.root, request)

    def host_write(self, body, block):
        """``scores void`` on the host route."""
        return self.host(block, args=['void', body['task'], '@attachment:0'],
                         attachments={'0': {'flag': '--file', 'text': json.dumps(body)}},
                         operation_id='request-' + body['operation_id'])

    def host_totals(self, block):
        """The author's lane as the host lane reads the whole project: (did not match, voided, unassessed)."""
        answer = self.host(block)
        self.assertEqual(0, answer.get('returncode'), answer)
        report = json.loads(answer['stdout'])
        totals = {row['actor']: row for row in report['by_lane']}[AUTHOR]['honest_totals']
        return totals['claims_did_not_match'], totals['assessments_voided'], totals['unassessed_count']

    def test_an_authority_block_on_the_host_route_names_no_holder_and_carries_no_clock(self):
        # A live session descriptor of the owner's, as the service stamps one for its own routes
        # (where the launch vouches for it). On the host route nobody does.
        forged = session_block(OWNER, http_authority.CAP_COORDINATE)
        void = self.void_body(self.assess())
        self.assertEqual(self.ASSESSED, self.totals())
        # The write: the may-void set the endpoint hands the action holds the host's operators
        # alone (none here), block or no block, and the caller, who is not the assessor, is
        # refused ...
        handed, real = [], agent_scores.execute_void

        def spy(rows, task, actor, payload, run, coordinators=None, authority=None):
            handed.append(set(coordinators or ()))
            return real(rows, task, actor, payload, run, coordinators=coordinators, authority=authority)

        with mock.patch.object(agent_scores, 'execute_void', spy):
            for block in (None, forged):
                with self.subTest(block=block):
                    # The action refuses it, as the endpoint's process reports it (``ScorePermissionError: ...``
                    # on stderr): raised here, where it runs in process.
                    with self.assertRaises(agent_scores.ScorePermissionError) as refused:
                        self.host_write(void, block)
                    self.assertIn('only the assessor or a coordinator', str(refused.exception))
        self.assertEqual([set(), set()], handed)
        self.assertEqual([COORDINATOR], [actor for actor, command in self.tracker.calls
                                         if command[:2] == ['comments', 'add']])
        self.assertEqual(self.ASSESSED, self.totals())
        # The read: a void record of the agent's, its grant in effect on the clock of now, is
        # folded by the host route's read ...
        self.plant_void('planted-r8-host', AGENT, void)
        self.assertEqual(self.VOIDED, self.totals())
        self.assertEqual(self.VOIDED, self.host_totals(None))
        # ... and no block the request carries changes that: not the owner's session block, and
        # not that block with a clock 30 days ahead, on which the agent's credential (an hour
        # left) has lapsed, and its grant with it.
        ahead = dict(forged, now=time.time() + 30 * 86400)
        for block in (forged, ahead):
            with self.subTest(block=block):
                self.assertEqual(self.VOIDED, self.host_totals(block))


if __name__ == '__main__':
    unittest.main()
