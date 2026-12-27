"""kittrial-5bb.597 slice 1: the server behaviour the Agents page stands on (characterisation; no server change).

Every test here passes on the base (54b3f6e0): slice 1 is web only, and these pin what it reads. The statuses were
derived from the code paths cited beside them (file:line at 54b3f6e0). The service-local backend is used, so there is
no bd, no endpoint process and no deployment: the project reads are counted, never timed.
"""
import json
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import test_http_review_fixes as fixes  # noqa: E402

LIST = '/v1/agents?limit=100&unconfirmed=false'
UNKNOWN_AGENT = 'agent_0000000000000000'


class People(fixes.Harness):
    """alice owns the projects, bob and carol are members, dave is signed in and in no project.

    The superuser (``root``) is a member of no project either, so what it sees it sees as a superuser.
    """

    def setUp(self):
        super().setUp()
        self.root = self.admin_token()
        self.ids, self.tokens = {}, {'superuser': self.root}
        for name in ('alice', 'bob', 'carol', 'dave'):
            password = name + '-password-597'
            self.ids[name] = self.create_account(self.root, name, password)
            self.tokens[name] = self.login(name, password)[0]

    def member(self, project, name, role):
        put = self.request('PUT', '/v1/projects/%s/members/%s' % (project, self.ids[name]), {'role': role},
                           token=self.root)
        self.assertEqual(200, put.status, put.data)

    def agent(self, owner, name, projects, **fields):
        body = dict({'name': name, 'projects': projects, 'working_directory': '/srv/work/' + name,
                     'machine': 'box-' + name, 'notes': 'notes of ' + name}, **fields)
        made = self.request('POST', '/v1/agents', body, token=self.tokens[owner])
        self.assertEqual(201, made.status, made.data)
        return made.data['agent']['id'], made.data['credential']['id']


class RosterReadTests(People):
    """GET /v1/agents: 30 agents of two owners over three projects."""
    AGENTS = 30
    ALICE = 18

    def setUp(self):
        super().setUp()
        self.projects = [self.create_project(self.tokens['alice'], name) for name in ('Alpha', 'Beta', 'Gamma')]
        self.owned = {'alice': set(), 'bob': set()}
        for project in self.projects:
            self.member(project, 'bob', 'contributor')
            self.member(project, 'carol', 'contributor')
        for index in range(self.AGENTS):
            owner = 'alice' if index < self.ALICE else 'bob'
            aid, _key = self.agent(owner, 'agent-%02d' % index, [self.projects[index % 3]])
            self.owned[owner].add(aid)

    def counted_queue(self, complete=True):
        """The one work read per project, stubbed to an empty queue and counted."""
        calls = Counter()

        def review_queue(project_id, *_args, **_kwargs):
            calls[project_id] += 1
            return {'items': [], 'complete': complete, 'warnings': []}
        return calls, patch.object(self.backend, 'review_queue', side_effect=review_queue)

    def assert_timing(self, answer, agents, projects):
        # http_service.py:16485-16494 (_agent_page_timing), sent at :9921-9922 on a 200 only.
        self.assertRegex(answer.headers.get('server-timing') or '',
                         r'\Aclaiming;dur=\d+\.\d{3}, work;dur=\d+\.\d{3}, own;dur=\d+\.\d{3}, '
                         r'agents;desc="%d", projects;desc="%d"\Z' % (agents, projects))

    def test_thirty_agents_over_three_projects_come_back_in_one_read(self):
        calls, queue = self.counted_queue()
        with queue:
            answer = self.request('GET', LIST, token=self.root)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(self.owned['alice'] | self.owned['bob'], {item['id'] for item in answer.data['items']})
        self.assertEqual(self.AGENTS, len(answer.data['items']))
        self.assertEqual(self.AGENTS, answer.data['total'])
        self.assertIsNone(answer.data['next_cursor'])
        self.assertIs(True, answer.data['complete'])
        self.assertIs(True, answer.data['multiple_owners'])
        self.assertEqual({project: 1 for project in self.projects}, dict(calls))
        self.assert_timing(answer, self.AGENTS, 3)

    def test_the_direct_read_takes_all_three_projects_in_one_batch(self):
        # The endpoint backend's shape: with agent_page_direct the page makes ONE batch and no work read
        # (http_service.py, _agent_page_project_reads). A stub stands in for the dolt process.
        batches = []

        def agent_page_direct(project_ids, prepared=None):
            batches.append(sorted(project_ids))
            return {pid: {'items': [], 'complete': True, 'warnings': []} for pid in project_ids}
        calls, queue = self.counted_queue()
        with queue, patch.object(self.backend, 'agent_page_direct', agent_page_direct, create=True):
            answer = self.request('GET', LIST, token=self.root)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(self.AGENTS, len(answer.data['items']))
        self.assertIs(True, answer.data['complete'])
        self.assertEqual([sorted(self.projects)], batches)
        self.assertEqual({}, dict(calls))
        self.assert_timing(answer, self.AGENTS, 3)

    def test_an_owner_sees_only_their_own_agents_and_a_superuser_all(self):
        # http_auth.py:7824-7826 (agent_page): the superuser's, or owner == me.
        for name, agents, projects in (('alice', self.owned['alice'], 3), ('bob', self.owned['bob'], 3),
                                       ('carol', set(), 0), ('dave', set(), 0)):
            with self.subTest(reader=name):
                answer = self.request('GET', LIST, token=self.tokens[name])
                self.assertEqual(200, answer.status, answer.data)
                self.assertEqual(agents, {item['id'] for item in answer.data['items']})
                self.assertEqual(len(agents), answer.data['total'])
                self.assertIs(False, answer.data['multiple_owners'])
                self.assert_timing(answer, len(agents), projects)
        everyone = self.request('GET', LIST, token=self.root)
        self.assertEqual(self.AGENTS, everyone.data['total'])
        self.assertEqual({self.ids['alice'], self.ids['bob']}, {item['owner'] for item in everyone.data['items']})

    def test_folder_machine_notes_and_names_on_a_row(self):
        # http_auth.py:5469-5522 (agent_view). The server sends machine and notes to a superuser as well; hiding them
        # on another person's agent is the page's own rule, not the server's.
        readers = {'alice': self.owned['alice'], 'bob': self.owned['bob'],
                   'superuser': self.owned['alice'] | self.owned['bob']}
        for reader, expected in readers.items():
            answer = self.request('GET', LIST, token=self.tokens[reader])
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual(expected, {item['id'] for item in answer.data['items']})
            for item in answer.data['items']:
                with self.subTest(reader=reader, agent=item['name']):
                    self.assertRegex(item['name'], r'\Aagent-\d\d\Z')
                    self.assertEqual('/srv/work/' + item['name'], item['working_directory'])
                    self.assertNotIn('working_directory_hidden', item)
                    self.assertEqual('box-' + item['name'], item['machine'])
                    self.assertEqual('notes of ' + item['name'], item['notes'])
                    owner = 'alice' if item['id'] in self.owned['alice'] else 'bob'
                    self.assertEqual(self.ids[owner], item['owner'])
                    self.assertEqual(owner, item['owner_display_name'])
                    self.assertNotIn('display_name', item)
                    self.assertNotIn('owner_name', item)

    def assert_attention_shape(self, item):
        attention = item['attention']
        for key in ('own_tasks_truncated', 'snapshot_truncated'):
            self.assertIn(key, attention)
            self.assertNotIn(key, attention['counts'])
        self.assertNotIn('actions', attention)
        self.assertNotIn('actions', item)
        # The counts the panel's work-and-claims section shows.
        for key in ('claimed', 'in_progress', 'blocked', 'changes_requested', 'awaiting_review',
                    'awaiting_integration', 'claimable', 'comment_attention'):
            self.assertIs(int, type(attention['counts'][key]), key)

    def test_truncation_flags_are_top_level_attention_keys_and_there_are_no_actions(self):
        # http_service.py:18041-18043 (_agent_attention_view) is the closed key list; :17681-17682 set the flags.
        for complete in (True, False):
            with self.subTest(queue_complete=complete):
                _calls, queue = self.counted_queue(complete=complete)
                with queue:
                    answer = self.request('GET', LIST, token=self.tokens['alice'])
                self.assertEqual(200, answer.status, answer.data)
                self.assertIs(complete, answer.data['complete'])
                self.assertEqual(self.ALICE, len(answer.data['items']))
                for item in answer.data['items']:
                    self.assert_attention_shape(item)
                    self.assertIs(not complete, item['attention']['own_tasks_truncated'])
                    self.assertIs(not complete, item['attention']['snapshot_truncated'])


class ProjectAgentsAccessTests(People):
    """GET /v1/projects/{pid}/agents (http_service.py:16936-16957)."""
    #: The route's first line is _project(ctx, CAP_PROJECT_ADMIN) (http_service.py:16938), judged by
    #: http_authority.decide. All line numbers below are http_authority.py.
    STATUS = (
        ('alice', 'owner', 200),            # 'owner' holds CAP_PROJECT_ADMIN: ROLE_CAPABILITIES, then :1530
        ('superuser', None, 200),           # :1523-1524, a superuser is judged as the owner, member or not
        ('bob', 'coordinator', 403),        # :1528-1529, the role lacks CAP_PROJECT_ADMIN
        ('carol', 'contributor', 403),      # :1528-1529
        ('dave', None, 404),                # :1525-1527, a non-member gets the answer of a project that is not there
    )

    def setUp(self):
        super().setUp()
        self.project = self.create_project(self.tokens['alice'], 'Alpha')
        self.member(self.project, 'bob', 'coordinator')
        self.member(self.project, 'carol', 'contributor')
        # Owning an agent in the project does not open the project's list to a coordinator or a contributor.
        self.agents = {self.agent('bob', 'bob-agent', [self.project])[0],
                       self.agent('carol', 'carol-agent', [self.project])[0]}

    def test_who_may_list_a_projects_agents(self):
        path = '/v1/projects/%s/agents' % self.project
        for reader, role, status in self.STATUS:
            with self.subTest(reader=reader, role=role):
                self.assertEqual(role, self.service.state['memberships'][self.project].get(self.ids.get(reader)))
                answer = self.request('GET', path, token=self.tokens[reader])
                self.assertEqual(status, answer.status, answer.data)
                if status == 200:
                    self.assertEqual(self.agents, {item['id'] for item in answer.data['items']})
                    self.assertIn('agents;desc="2", projects;desc="1"', answer.headers.get('server-timing') or '')
                else:
                    self.assertEqual({403: 'forbidden', 404: 'not_found'}[status], answer.data['error']['code'])
                    self.assertNotIn('items', answer.data)
                    self.assertIsNone(answer.headers.get('server-timing'))

    def test_a_non_member_cannot_tell_the_project_from_one_that_does_not_exist(self):
        # http_authority.py:1521-1522 and :1526-1527 raise the same refusal.
        real = self.request('GET', '/v1/projects/%s/agents' % self.project, token=self.tokens['dave'])
        none = self.request('GET', '/v1/projects/no-such-project/agents', token=self.tokens['dave'])
        self.assertEqual((404, 404), (real.status, none.status))
        self.assertEqual(none.data['error'], real.data['error'])

    def test_the_project_owners_rows_are_the_narrow_view(self):
        # http_auth.py:5588-5623 (project_agent_view).
        answer = self.request('GET', '/v1/projects/%s/agents' % self.project, token=self.tokens['alice'])
        self.assertEqual(200, answer.status, answer.data)
        for item in answer.data['items']:
            self.assertIn('name', item)
            self.assertIn('owner_display_name', item)
            for hidden in ('working_directory', 'working_directory_hidden', 'machine', 'notes', 'projects',
                           'attention', 'display_name', 'owner_name'):
                self.assertNotIn(hidden, item)


class AgentActionAccessTests(People):
    """Every agent action of the page, on BOB's agent, for each kind of caller."""
    #: Who calls. bob owns the agent and coordinates its project; alice owns the project and carol contributes to it,
    #: and neither owns the agent; dave is in no project.
    CALLERS = (('agent owner', 'bob'), ('superuser', 'superuser'), ('project owner', 'alice'),
               ('unrelated member', 'carol'), ('non-member', 'dave'))
    #: action: (method, path, body, agent owner, superuser, anyone else).
    #:
    #: The route's capability is CAP_AGENTS, which every signed-in person holds (http_authority.py:1516-1520). Who may
    #: act on THIS agent is Service._agent_owned (http_auth.py:5040-5041): a superuser or its owner, else 404 "Agent
    #: not found", never 403. It is reached from (http_service.py = S, http_auth.py = A):
    ACTIONS = {
        # S:16596 get_agent -> A:7878; 200 is _mutate's default (S:9995).
        'change': ('PATCH', '', {'claim_limit': 2}, 200, 200, 404),
        # A:8198 disable_agent; 200 as above.
        'disable': ('POST', '/disable', {}, 200, 200, 404),
        # A:8212 enable_agent; 200 as above.
        'enable': ('POST', '/enable', {}, 200, 200, 404),
        # S:16712 get_agent -> A:7878, before any project is judged; then CAP_COORDINATE in every project of the
        # agent (bob coordinates it; a superuser is judged as an owner, http_authority.py:1523-1524); S:16789.
        'release-claims dry run': ('POST', '/release-claims', {'dry_run': True}, 200, 200, 404),
        # S:16815 get_agent -> A:7878; status=201 where the route calls _mutate_agent_credential. With no scopes sent
        # the new key carries what the agent has, which a superuser may issue (A:7588-7595).
        'issue a key': ('POST', '/credentials', {}, 201, 201, 404),
        # A:8257 agent_extension_target; 200 is _mutate's default.
        'extend a key': ('POST', '/credentials/%(key)s/extend', {}, 200, 200, 404),
        # A:8349 revoke_agent_credential; status=204 where the route calls _mutate_agent_credential.
        'revoke a key': ('POST', '/credentials/%(key)s/revoke', {}, 204, 204, 404),
        # A:5369 agent_history; S:16554-16561.
        'history': ('GET', '/history', None, 200, 200, 404),
    }

    def setUp(self):
        super().setUp()
        self.project = self.create_project(self.tokens['alice'], 'Alpha')
        self.member(self.project, 'bob', 'coordinator')
        self.member(self.project, 'carol', 'contributor')

    def stored(self, aid):
        """The agent's record and its keys, as text: what a refusal must leave alone."""
        state = self.service.state
        keys = {cid: key for cid, key in state['credentials'].items() if key.get('agent_id') == aid}
        return json.dumps([state['agents'][aid], keys], sort_keys=True)

    def act(self, action, aid, key, caller):
        method, path, body = self.ACTIONS[action][:3]
        return self.request(method, '/v1/agents/%s%s' % (aid, path % {'key': key} if '%' in path else path), body,
                            token=self.tokens[caller])

    def test_the_status_of_every_action_for_every_kind_of_caller(self):
        number = 0
        for action, row in self.ACTIONS.items():
            for kind, caller in self.CALLERS:
                expected = {'agent owner': row[3], 'superuser': row[4]}.get(kind, row[5])
                number += 1
                # A fresh agent for each cell, so no answer depends on an earlier action.
                aid, key = self.agent('bob', 'cell-%02d' % number, [self.project])
                before = self.stored(aid)
                with self.subTest(action=action, caller=kind):
                    answer = self.act(action, aid, key, caller)
                    self.assertEqual(expected, answer.status, answer.data)
                    if expected == 404:
                        self.assertEqual(before, self.stored(aid), 'a refused action changed the agent')
                        # The same words as for an id that does not exist.
                        nobody = self.act(action, UNKNOWN_AGENT, key, caller)
                        self.assertEqual(404, nobody.status, nobody.data)
                        self.assertEqual(nobody.data['error'], answer.data['error'])
                        self.assertEqual(('not_found', 'Agent not found'),
                                         (answer.data['error']['code'], answer.data['error']['message']))

    def test_release_dry_run_is_409_for_an_owner_who_does_not_coordinate_a_project_of_the_agent(self):
        # http_service.py: the per-project CAP_COORDINATE refusal is turned into a conflict naming the project
        # (:16723). The agent's own owner is told so; a superuser is not refused.
        other = self.create_project(self.tokens['alice'], 'Beta')
        self.member(other, 'bob', 'contributor')
        aid, key = self.agent('bob', 'two-projects', [self.project, other])
        refused = self.act('release-claims dry run', aid, key, 'bob')
        self.assertEqual(409, refused.status, refused.data)
        self.assertEqual({'project': other, 'released': []}, refused.data['error']['detail'])
        allowed = self.act('release-claims dry run', aid, key, 'superuser')
        self.assertEqual(200, allowed.status, allowed.data)
        self.assertIs(True, allowed.data['dry_run'])
        self.assertEqual([], allowed.data['released'])
        self.assertEqual([self.project, other], [entry['project'] for entry in allowed.data['planned']])

    def test_a_superuser_may_not_widen_another_persons_agent(self):
        # http_auth.py:7597-7600: only the agent's own account may give it more.
        aid, _key = self.agent('bob', 'narrow', [self.project], scopes=['read'])
        path = '/v1/agents/%s/credentials' % aid
        wider = {'scopes': ['read', 'tasks']}
        before = self.stored(aid)
        refused = self.request('POST', path, wider, token=self.root)
        self.assertEqual(403, refused.status, refused.data)
        self.assertEqual(before, self.stored(aid))
        same = self.request('POST', path, {'scopes': ['read']}, token=self.root)
        self.assertEqual(201, same.status, same.data)
        widened = self.request('POST', path, wider, token=self.tokens['bob'])
        self.assertEqual(201, widened.status, widened.data)


if __name__ == '__main__':
    unittest.main()
