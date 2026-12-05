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
  being judged live there too.

``endpoint.py`` imports fcntl, so the module is skipped where that import fails (Windows).
"""
import json
import sys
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
from test_endpoint_authority_block import (
    AGENT, AUTHOR, CONTRIBUTOR, COORDINATOR, EndpointHarness, OWNER, PROJECT, Tracker, _Completed, agent_block,
    session_block,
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

    def test_a_granted_agents_void_is_written_and_honoured_and_the_grant_is_judged_live(self):
        void = self.void_body(self.assess())
        self.assertEqual(self.ASSESSED, self.totals())
        # The service asks for the first write standing the agent holds (reviews.write here).
        written = self.write('void', void, agent_block(http_authority.CAP_REVIEWS), AGENT)
        self.assertEqual(0, written['returncode'], written)
        self.assertEqual(self.VOIDED, self.totals())
        # The grant taken back: the void is no longer honoured, and the action itself refuses a
        # new one (the descriptor still names a standing the credential holds).
        self.state['coordinator_grants'] = {}
        self.save()
        self.assertEqual(self.ASSESSED, self.totals())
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
        # The grant is capped by its owner's live role: the owner of the agent lowered to a
        # contributor, it confers nothing.
        self.state['memberships'][PROJECT][COORDINATOR] = 'contributor'
        self.save()
        self.assertEqual(self.ASSESSED, self.totals())
        self.state['memberships'][PROJECT][COORDINATOR] = 'coordinator'
        self.save()
        self.assertEqual(self.VOIDED, self.totals())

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


if __name__ == '__main__':
    unittest.main()
