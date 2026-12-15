"""kittrial-5bb.518: an agent is told, on the reads it makes, whether it may approve a delivery and why.

``approval_permission`` is informational and grants nothing: it is worked out by the functions the approve route
calls, so the two cannot disagree. Who may approve is UNCHANGED by this task: the matrix below stores the answers
of the tree it was built on, .516 + .519 (the approve POST of a granted coordinator agent, six cases x three
settings x the installation's setting on and off = 36 cells) as literal expectations, and checks in every cell that
``may_approve`` equals the POST and that the reason is the route's own sentence.

The permission matrix uses HTTP routes with the in-process backend. ApprovalReadCounts invokes the
read handlers directly with a stub service and in-memory rows. The real-bd permission path is in
tests/test_coordinator_grant_real.py.
"""
import sys
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import approval_matrix
import http_service
import work

API = http_service.ApiHandler

import test_agent_approval_credentials as credentials

# The approve POST of the granted coordinator agent on .516 + .519 (the tree .518 was built on; .518 does not touch
# the route), recorded by running tests/approval_matrix.py there: ``case|setting|installation setting`` -> (status,
# the message of a refusal). By-person and damaged cells are .519's literals B1/B3, which are c01d067's.
M1 = ("This contribution was delivered under your person's own account id, which their own "
    "session also writes, so it cannot be told from your person's work. Issue the worker's "
    'credential with a name, or set the worker up from My agents. On this project a coordinator'
    ' agent may approve the work of another agent of the same person, or of a worker credential'
    ' of that person issued with a name no other account has held (agent approvals: by agent), '
    "but never its own work (its own sub-workers count as its own work) or its person's own "
    'work: somebody of another party who may approve here must approve it (another coordinator '
    'or owner of this project, or a superuser).')

M2 = ('This contribution was delivered under lane-s, a name that worker credentials of more than '
    "one account have held. One of those accounts is this agent's, and nothing on the record "
    'says which credential wrote it, so it counts as the work of each of them. Issue a '
    'credential with a name no other account has held, or set the worker up from My agents. On '
    'this project a coordinator agent may approve the work of another agent of the same person,'
    ' or of a worker credential of that person issued with a name no other account has held '
    '(agent approvals: by agent), but never its own work (its own sub-workers count as its own '
    "work) or its person's own work: somebody of another party who may approve here must "
    'approve it (another coordinator or owner of this project, or a superuser).')

M3 = ('This contribution was delivered by this agent itself. If another worker uses a copy of '
    "this agent's credential, set it up as a new agent from My agents. On this project a "
    'coordinator agent may approve the work of another agent of the same person, or of a worker'
    ' credential of that person issued with a name no other account has held (agent approvals: '
    'by agent), but never its own work (its own sub-workers count as its own work) or its '
    "person's own work: somebody of another party who may approve here must approve it (another"
    ' coordinator or owner of this project, or a superuser).')

BEFORE = {
    'another-agent|by-agent|off': (201, None),
    'another-agent|by-agent|on': (201, None),
    'another-agent|by-person|off': (403, credentials.B1),
    'another-agent|by-person|on': (403, credentials.B1),
    'another-agent|damaged|off': (403, credentials.B1),
    'another-agent|damaged|on': (403, credentials.B1),
    'independent|by-agent|off': (201, None),
    'independent|by-agent|on': (201, None),
    'independent|by-person|off': (201, None),
    'independent|by-person|on': (201, None),
    'independent|damaged|off': (201, None),
    'independent|damaged|on': (201, None),
    'own-person|by-agent|off': (403, M1),
    'own-person|by-agent|on': (403, M1),
    'own-person|by-person|off': (403, credentials.B1),
    'own-person|by-person|on': (403, credentials.B1),
    'own-person|damaged|off': (403, credentials.B1),
    'own-person|damaged|on': (403, credentials.B1),
    'own-worker-credential|by-agent|off': (403, M2),
    'own-worker-credential|by-agent|on': (403, M2),
    'own-worker-credential|by-person|off': (403, credentials.B3),
    'own-worker-credential|by-person|on': (403, credentials.B3),
    'own-worker-credential|damaged|off': (403, credentials.B3),
    'own-worker-credential|damaged|on': (403, credentials.B3),
    'own-work|by-agent|off': (403, M3),
    'own-work|by-agent|on': (403, M3),
    'own-work|by-person|off': (403, credentials.B1),
    'own-work|by-person|on': (403, credentials.B1),
    'own-work|damaged|off': (403, credentials.B1),
    'own-work|damaged|on': (403, credentials.B1),
    'worker-credential|by-agent|off': (201, None),
    'worker-credential|by-agent|on': (201, None),
    'worker-credential|by-person|off': (403, credentials.B1),
    'worker-credential|by-person|on': (403, credentials.B1),
    'worker-credential|damaged|off': (403, credentials.B1),
    'worker-credential|damaged|on': (403, credentials.B1),
}


ALLOWED_BY = {'another-agent': 'another agent of its own person',
              'worker-credential': 'a worker credential of its own person issued with a name no other account has held'}


class Matrix(approval_matrix.MatrixFixture):

    def brief(self, task):
        return self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.project, task), token=self.agent).data['review']

    def queue_row(self, task):
        items = self.request('GET', '/v1/projects/%s/queue' % self.project, token=self.agent).data['items']
        return next(item for item in items if item['id'] == task)

    def test_who_may_approve_is_unchanged_and_may_approve_and_the_reason_are_the_routes(self):
        seen = 0
        for case, mode, installation, task, contribution in self.cells():
            key = '%s|%s|%s' % (case, mode, 'on' if installation else 'off')
            with self.subTest(cell=key):
                permission = self.brief(task)['approval_permission']
                row = self.queue_row(task)['approval_permission']
                posted = self.approve(self.agent, task, contribution)
                status, message = BEFORE[key]
                self.assertEqual(status, posted.status, posted.data)                 # the route is unchanged
                self.assertEqual(status == 201, permission['may_approve'])
                self.assertEqual(permission, row)
                # A worker credential refused under by-person and damaged is a name of the party like any other.
                label = 'own-worker-credential' if case == 'worker-credential' and mode != 'by-agent' else case
                self.assertEqual(label, permission['case'])
                self.assertEqual(('by-person', True) if mode == 'damaged' else (mode, False),
                                 (permission['setting']['mode'], permission['setting']['damaged']))
                if status == 403:
                    self.assertEqual(message, posted.data['error']['message'])
                    self.assertEqual(message, permission['reason'])            # the route's own sentence
                else:
                    self.assertEqual(201, posted.status)
                    if case == 'independent':
                        expected = 'You may approve this: it was delivered by another party.'
                    else:
                        setting = permission['setting']
                        self.assertEqual(self.ids['olive'], setting['set_by'])
                        expected = ("You may approve this: the project's setting Approvals by coordinator agents is "
                                    "by-agent (set by %s at %s), so a coordinator agent may approve %s."
                                    % (setting['set_by_display_name'], setting['set_at'], ALLOWED_BY[case]))
                    self.assertEqual(expected, permission['reason'])
                seen += 1
        self.assertEqual(36, seen)
        self.assertEqual(36, len(BEFORE))

    def test_by_person_and_damaged_cells_are_byte_identical_to_c01d067(self):
        """.519's literals B1, B3 and B7 are c01d067's answers; every refused by-person/damaged cell is one of them."""
        for key, (status, message) in BEFORE.items():
            case, mode, _ = key.split('|')
            if mode == 'by-agent' or status == 201:
                continue
            with self.subTest(cell=key):
                self.assertEqual(credentials.B3 if case == 'own-worker-credential' else credentials.B1, message)
        for mode in ('by-person', 'damaged'):
            self.set_project_setting(mode)
            for installation in (False, True):
                self.service.approval_by_another_party = installation
                task, contribution = self.deliver(self.tokens['carl'])
                self.backend._task(self.project, task)['assignee'] = 'lane-c'
                refused = self.approve(self.agent, task, contribution)
                self.assertEqual((403, credentials.B7), (refused.status, refused.data['error']['message']), (mode, installation))
                self.assertEqual(credentials.B7, self.brief(task)['approval_permission']['reason'])




class Reads(approval_matrix.MatrixFixture):
    """What each read says, with no approve tried."""

    def brief(self, task, token=None):
        return self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (self.project, task),
                            token=token or self.agent).data['review']

    def next_reason(self, task):
        data = self.request('GET', '/v1/agents/me/next', token=self.agent).data
        return [a['reason'] for a in data['next_actions'] if a['task'] == task and a['kind'] == 'to-review']

    def agent_prompt(self):
        found = self.request('GET', '/v1/me/work', token=self.tokens['cora']).data
        return next(p for p in found['agent_prompts'] if p['agent_id'] == self.agent_id)['text']

    def test_by_agent_a_sibling_deliverys_brief_says_you_may_approve_and_no_wait(self):
        self.service.approval_by_another_party = True            # the case that told the agent to wait
        task, _ = self.deliver(self.other)
        review = self.brief(task)
        self.assertNotEqual(work.APPROVAL_WAIT, review['waiting_for_approval'])
        permission = review['approval_permission']
        self.assertEqual((True, 'another-agent'), (permission['may_approve'], permission['case']))
        self.assertEqual("You may approve this: the project's setting Approvals by coordinator agents is by-agent "
                         "(the default; nobody has set it), so a coordinator agent may approve another agent of its "
                         "own person.", permission['reason'])
        self.assertEqual({'mode': 'by-agent', 'set_by': None, 'set_by_display_name': None, 'set_at': None,
                          'damaged': False}, permission['setting'])

    def test_the_sentence_names_who_set_the_setting_and_when(self):
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/agent-approval' % self.project,
                                           {'agent_approval': 'by-agent'}, token=self.tokens['olive']).status)
        task, _ = self.deliver(self.other)
        permission = self.brief(task)['approval_permission']
        setting = permission['setting']
        self.assertEqual(self.ids['olive'], setting['set_by'])
        self.assertTrue(setting['set_at'])
        self.assertIn('(set by %s at %s)' % (setting['set_by_display_name'] or setting['set_by'], setting['set_at']),
                      permission['reason'])

    def test_by_person_the_brief_says_another_party_must_approve(self):
        self.service.approval_by_another_party = True
        self.set_project_setting('by-person')
        task, _ = self.deliver(self.other)
        review = self.brief(task)
        self.assertEqual(work.APPROVAL_WAIT, review['waiting_for_approval'])
        permission = review['approval_permission']
        self.assertEqual((False, 'another-agent'), (permission['may_approve'], permission['case']))
        refused = self.approve(self.agent, task, _)
        self.assertEqual((403, refused.data['error']['message']), (403, permission['reason']))
        self.assertEqual([], self.next_reason(task))               # and it is not offered

    def test_a_damaged_stored_value_reads_as_by_person_with_damaged_true(self):
        self.set_project_setting('damaged')
        task, _ = self.deliver(self.other)
        permission = self.brief(task)['approval_permission']
        self.assertEqual((False, 'by-person', True), (permission['may_approve'], permission['setting']['mode'],
                                                       permission['setting']['damaged']))

    def test_its_own_delivery_is_never_approvable_under_either_setting(self):
        for mode in ('by-agent', 'by-person'):
            with self.subTest(mode=mode):
                self.set_project_setting(mode)
                task, _ = self.deliver(self.agent)
                permission = self.brief(task)['approval_permission']
                self.assertEqual((False, 'own-work'), (permission['may_approve'], permission['case']))
                refused = self.approve(self.agent, task, _)
                self.assertEqual(refused.data['error']['message'], permission['reason'])

    def test_the_worker_credential_cases_are_named_and_use_the_routes_words(self):
        # lane-c: a name only cora has held. Approvable under by-agent; a name of the party under by-person.
        self.set_project_setting('by-agent')
        task, contribution = self.deliver(self.lane_c)
        permission = self.brief(task)['approval_permission']
        self.assertEqual((True, 'worker-credential'), (permission['may_approve'], permission['case']))
        setting = permission['setting']
        self.assertEqual("You may approve this: the project's setting Approvals by coordinator agents is by-agent "
                         "(set by %s at %s), so a coordinator agent may approve a worker credential of its own "
                         "person issued with a name no other account has held."
                         % (setting['set_by_display_name'], setting['set_at']), permission['reason'])
        self.assertEqual(201, self.approve(self.agent, task, contribution).status)
        for mode in ('by-person', 'damaged'):
            self.set_project_setting(mode)
            task, contribution = self.deliver(self.lane_c)
            permission = self.brief(task)['approval_permission']
            refused = self.approve(self.agent, task, contribution)
            self.assertEqual((False, 'own-worker-credential', 403), (permission['may_approve'], permission['case'], refused.status))
            self.assertEqual(refused.data['error']['message'], permission['reason'])
        # lane-s: a name another account held first, refused under every setting.
        for mode in ('by-agent', 'by-person'):
            self.set_project_setting(mode)
            task, contribution = self.deliver(self.lane_s)
            permission = self.brief(task)['approval_permission']
            refused = self.approve(self.agent, task, contribution)
            self.assertEqual((False, 'own-worker-credential', 403), (permission['may_approve'], permission['case'], refused.status))
            self.assertEqual(refused.data['error']['message'], permission['reason'])

    def test_the_other_cases_have_their_sentences(self):
        task, _ = self.deliver(self.tokens['carl'])
        permission = self.brief(task)['approval_permission']
        self.assertEqual((True, 'independent', 'You may approve this: it was delivered by another party.'),
                         (permission['may_approve'], permission['case'], permission['reason']))
        task, contribution = self.deliver(self.tokens['cora'])
        permission = self.brief(task)['approval_permission']
        refused = self.approve(self.agent, task, contribution)
        self.assertEqual((False, 'own-person', 403), (permission['may_approve'], permission['case'], refused.status))
        self.assertEqual(refused.data['error']['message'], permission['reason'])

    def test_a_person_coordinator_under_the_installations_setting_still_sees_the_wait(self):
        """Condition 3: the brief fix hides nothing from a PERSON, whatever the project's agent setting says."""
        self.service.approval_by_another_party = True
        self.assertEqual(200, self.member('cora', 'coordinator', token=self.admin).status)         # a PERSON who is a coordinator
        for mode in ('by-agent', 'by-person'):
            with self.subTest(mode=mode):
                self.set_project_setting(mode)
                for deliverer, case, waits in ((self.other, 'own-person', True), (self.tokens['cora'], 'own-person', True),
                                               (self.tokens['carl'], 'independent', False)):
                    task, contribution = self.deliver(deliverer)
                    review = self.brief(task, token=self.tokens['cora'])
                    self.assertEqual(waits, review['waiting_for_approval'] == work.APPROVAL_WAIT, (case, review))
                    permission = review['approval_permission']
                    self.assertEqual((not waits, case), (permission['may_approve'], permission['case']))
                    posted = self.approve(self.tokens['cora'], task, contribution)
                    self.assertEqual(201 if not waits else 403, posted.status, posted.data)

    def test_the_queue_shows_the_permission_before_any_attempt(self):
        task, _ = self.deliver(self.other)
        listed = next(item for item in self.request('GET', '/v1/projects/%s/queue' % self.project,
                                                    token=self.agent).data['items'] if item['id'] == task)
        self.assertEqual((True, 'another-agent', 'by-agent'),
                         (listed['approval_permission']['may_approve'], listed['approval_permission']['case'],
                          listed['approval_permission']['setting']['mode']))
        self.assertEqual('awaiting-review', self.brief(task)['state'])          # nothing was tried
        self.set_project_setting('by-person')
        listed = next(item for item in self.request('GET', '/v1/projects/%s/queue' % self.project,
                                                    token=self.agent).data['items'] if item['id'] == task)
        self.assertFalse(listed['approval_permission']['may_approve'])

    def test_next_actions_name_the_setting_and_the_case(self):
        task, _ = self.deliver(self.other)
        reason = self.next_reason(task)[0]
        self.assertTrue(reason.startswith('A contribution by another agent of your person awaits review.'))
        self.assertTrue(reason.endswith('(agent_approval: by-agent; case: another-agent)'))
        self.assertIn("so a coordinator agent may approve another agent of its own person", reason)
        indep, _ = self.deliver(self.tokens['carl'])
        reason = self.next_reason(indep)[0]
        self.assertTrue(reason.endswith('(agent_approval: by-agent; case: independent)'))

    def test_my_works_prompt_for_the_agent_uses_the_agents_own_permission(self):
        task, _ = self.deliver(self.other)
        own, _ = self.deliver(self.agent)
        text = self.agent_prompt()
        line = next(l for l in text.split('\n') if task in l)
        self.assertIn('; you may approve this (another-agent)', line)
        self.assertIn('; you may NOT approve this (own-work): another party must', next(l for l in text.split('\n') if own in l))
        self.set_project_setting('by-person')
        line = next(l for l in self.agent_prompt().split('\n') if task in l)
        self.assertIn('; you may NOT approve this (another-agent): another party must', line)

    def test_rule_five_of_the_prompt_says_the_grant_and_the_setting_decide(self):
        self.deliver(self.other)
        text = self.agent_prompt()
        self.assertIn("Approvals and integration stay your owner's decision unless your coordinator grant and the "
                      "project's agent-approval setting allow them; the task brief's approval_permission says which, "
                      "for each delivery.", text)
        self.assertNotIn("unless they tell you otherwise", text)

    def test_my_work_rows_of_a_person_carry_the_persons_permission(self):
        self.service.approval_by_another_party = False
        task, _ = self.deliver(self.tokens['carl'])
        rows = self.request('GET', '/v1/me/work', token=self.tokens['cora']).data['to_review']
        row = next(r for r in rows if r['id'] == task)
        self.assertEqual((True, 'independent'), (row['approval_permission']['may_approve'], row['approval_permission']['case']))

    def test_me_answers_the_agent_md_version_and_note(self):
        found = self.request('GET', '/v1/agents/me', token=self.agent).data['agent_md']
        self.assertEqual({'version': 6, 'note': (
            "If your .orchestra/AGENT.md has no version line or an older one, it predates current guidance. The "
            "server's reads are authoritative over it: the brief's approval_permission decides whether you may "
            "approve. Ask your owner to re-run set-up from My agents to refresh the file.")}, found)


class ApprovalReadCounts(unittest.TestCase):
    """Count the route's setting reads with an in-memory queue and no HTTP client."""

    def setUp(self):
        self.project = {'id': 'pp', 'name': 'Project', 'members': ['coordinator']}
        self.person = http_service.Principal('coordinator', 'Coordinator', False, 'session', 'coordinator')
        self.agent = http_service.Principal('coordinator', 'Coordinator', False, 'credential',
                                            'agent-coordinator', agent_id='agent-coordinator')
        self.now = time.time()
        self.service = SimpleNamespace(
            agent_approval=unittest.mock.Mock(return_value={'mode': 'by-agent'}),
            capabilities_for=unittest.mock.Mock(return_value={http_service.CAP_READ, http_service.CAP_APPROVE}),
            check_authority=lambda *_: None,
            actor_names=lambda actors: {},
            actor_parties=lambda actor, *_, **__: {self.person.actor if actor == self.agent.actor else actor},
            list_projects=lambda principal: [self.project],
            list_agents=lambda principal, moment=None, wake_snapshots=None: [],
            agent_credential_warnings=lambda _agents: [],
            approval_by_another_party=True,
            cursor_key=lambda: b'approval-count-cursor-key',
            public_url=None,
            _now=lambda: self.now,
            _expiry_now=lambda: self.now,
        )

    def read(self, route, principal, count, query=None):
        handler = API.__new__(API)
        handler.service = self.service
        handler.backend = SimpleNamespace()
        rows = [{'id': 'task-%03d' % n, 'title': 'row %d' % n, 'status': 'open',
                 'review_state': 'awaiting-review', 'assignee': 'contributor',
                 'contribution_author': 'contributor', 'priority': 2} for n in range(count)]
        handler._review_queue = unittest.mock.Mock(return_value={'items': rows, 'complete': True})
        ctx = http_service.RouteContext(
            principal, None, query or {}, {'pid': self.project['id']} if query else {},
            'approval-count', None, None, 'bearer', False, None,
        )
        self.service.agent_approval.reset_mock()
        self.service.capabilities_for.reset_mock()
        status, response = route(handler, ctx)
        self.assertEqual(200, status, response)
        self.service.agent_approval.assert_called_once_with(self.project['id'])
        if route is API.me_work:
            handler._review_queue.assert_called_once_with(self.project['id'], shared=True)
        return response, self.service.capabilities_for.call_count

    def test_a_queue_of_200_awaiting_rows_reads_the_setting_once(self):
        query = {'limit': '100'}
        few, caps_few = self.read(API.project_queue, self.agent, 2, query)
        many, caps_many = self.read(API.project_queue, self.agent, 200, query)
        self.assertEqual((2, 100), (len(few['items']), len(many['items'])))
        self.assertEqual(caps_few, caps_many)
        self.assertTrue(many['next_cursor'])
        second, caps_second = self.read(API.project_queue, self.agent, 200,
                                        dict(query, cursor=many['next_cursor']))
        self.assertEqual(100, len(second['items']))
        self.assertEqual(caps_many, caps_second)
        items = many['items'] + second['items']
        self.assertEqual(200, len({item['id'] for item in items}))
        self.assertTrue(all(item['approval_permission']['may_approve'] for item in items))

    def test_my_work_with_200_awaiting_rows_reads_the_setting_as_often_as_with_2(self):
        import owner_ledger
        from test_owner_todos import OwnerTodoTests

        def check(person, expected_attention=None):
            capability_reads = []
            for count, visible in ((2, 2), (200, 100)):
                with self.subTest(count=count), unittest.mock.patch.object(
                        owner_ledger, 'transaction', wraps=owner_ledger.transaction) as owner_reads:
                    response, caps = self.read(API.me_work, person, count)
                    capability_reads.append(caps)
                    self.assertEqual(visible, len(response['to_review']))
                    self.assertTrue(all(row['approval_permission']['may_approve'] for row in response['to_review']))
                    if expected_attention is None:
                        self.assertNotIn('owner_attention', response)
                        owner_reads.assert_not_called()
                    else:
                        self.assertEqual(expected_attention, response['owner_attention'])
                        owner_reads.assert_called_once_with(self.service.store)
            if len(capability_reads) == 2:
                self.assertEqual(*capability_reads)

        with self.subTest(ledger='no store'):
            check(self.person)

        # Use the same review queue fixture with a real account and owner ledger.
        fixture = OwnerTodoTests(methodName='runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        service = fixture.f.service
        person = service.authenticate(fixture.f.owner)
        with unittest.mock.patch.object(self, 'service', service), \
                unittest.mock.patch.dict(self.project, id=fixture.f.source), \
                unittest.mock.patch.object(service, 'agent_approval', wraps=service.agent_approval), \
                unittest.mock.patch.object(service, 'capabilities_for', wraps=service.capabilities_for):
            with self.subTest(ledger='to-dos absent'):
                check(person)
            fixture.add()
            with self.subTest(ledger='one open to-do'):
                check(person, {'open_todos': 1, 'unread_replies': 0})


if __name__ == '__main__':
    unittest.main()
