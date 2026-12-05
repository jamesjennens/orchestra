"""The web Lanes panel on the project page (kittrial-5bb.263; design section 4).

Two surfaces, as the neighbouring web tests are split:

* ``GET /v1/projects/<pid>/lanes`` -- the route the panel reads. It is readable by a project
  member (``CAP_READ``); a non-member and a member of another project are refused before
  anything is read; its threshold (``idle_minutes``) reaches the ONE board read unchanged,
  so the rows and the three flags change with it; a threshold outside 1..10080 is refused
  400; and the route scopes the read for its OWN viewer instead of inheriting the
  transport's answer: an installation operator (``review_workflow.listed_operator_actor``),
  a project owner or coordinator, or an agent holding a live coordinator grant sees every
  lane (``scope_basis`` says which), and anyone else is scoped to their own agents' lanes, exactly the contributor route's rule.
* the page's own rendering, in the repository's page-test form: ``tests/web_lanes_page.mjs``
  under Node, driven by the Python test below, over a stubbed transport (no server needed).

Nothing here computes an age or a flag: the assertions read what ``lanes.read`` answered.
"""
import json
import shutil
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import lane_state
from requirements import canonical_bytes
from test_http_service import ServerHarness


def without_request_id(body):
    """The answer without the per-request id, so two refusals can be compared."""
    return {key: value for key, value in (body or {}).items() if key != 'request_id'}

try:
    import endpoint
except ImportError:               # endpoint.py imports fcntl; POSIX only
    endpoint = None


class LanesRouteCase(ServerHarness):
    """An owner (olive), two contributors (carl, dana), an outsider (otto) and two lanes."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.ids = {}
        for name in ('olive', 'carl', 'dana', 'otto'):
            self.ids[name] = self.create_account(self.admin, name, name + '-password-1')
        for name in ('olive', 'carl', 'dana', 'otto'):
            setattr(self, name, self.login(name, name + '-password-1')[0])
        self.project = self.create_project(self.olive, 'Alpha')
        self.other = self.create_project(self.otto, 'Elsewhere')
        for name in ('carl', 'dana'):
            added = self.request('PUT', '/v1/projects/%s/members/%s'
                                 % (self.project, self.ids[name]), {'role': 'contributor'},
                                 token=self.olive)
            self.assertEqual(200, added.status, added.data)
        # Two lanes, both holding work: each contributor claims the task it holds.
        self.carl_task = self.create_task(self.olive, self.project, "Carl's work").data['id']
        self.dana_task = self.create_task(self.olive, self.project, "Dana's work").data['id']
        for token, task in ((self.carl, self.carl_task), (self.dana, self.dana_task)):
            claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                   % (self.project, task), {}, token=token)
            self.assertEqual(200, claimed.status, claimed.data)

    # -- fixtures --------------------------------------------------------------
    def path(self, suffix=''):
        return '/v1/projects/%s%s' % (self.project, suffix)

    def lanes(self, token, query=''):
        return self.request('GET', self.path('/lanes' + query), token=token)

    def plant_coordination(self, operators=(), sessions=()):
        """The host's ``host-coordination`` answer: the endpoint's own operator inputs.

        The installation's operator allowlist and the project's session registry (each
        session actor with the principal it is mapped to) are what
        ``review_workflow.listed_operator_actor`` is given, so the route's scope is decided
        by the same definition -- and therefore the same data -- the endpoint itself uses.
        """
        document = {'schema_version': 1, 'operators': sorted(operators),
                    'sessions': [dict(item) for item in sessions], 'sessions_note': None}
        self.backend.host_coordination = lambda project_id, fresh=False: dict(document)
        return document

    def plant_declared_wait(self, task_id, actor, age_seconds=2 * 86400,
                            state='waiting-on-coordinator', waiting_on='coordinator',
                            expect_by=None, not_before=None):
        """Plant the checkpoint and the lane-state record a lane declared its wait with.

        Timestamps are set by the test, so the threshold's effect on the flags is the
        test's own data and never the machine's clock.
        """
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        comments = self.backend.state['tasks'][task_id].setdefault('comments', [])
        comments.append({'id': 'comment_checkpoint_planted', 'issue_id': task_id, 'author': actor,
                         'text': 'a checkpoint', 'created_at': stamp})
        payload = {'schema_version': 1, 'task': task_id, 'checkpoint': 'comment_checkpoint_planted',
                   'state': state, 'waiting_on': waiting_on}
        if expect_by is not None:
            payload['expect_by'] = expect_by
        if not_before is not None:
            payload['not_before'] = not_before
        comments.append({'id': 'comment_lane_state_planted', 'issue_id': task_id, 'author': actor,
                         'text': lane_state.PREFIX + canonical_bytes(payload).decode(),
                         'created_at': stamp})
        return stamp

    def lane_row(self, payload, actor):
        return next(row for row in payload['items'] if row['actor'] == actor)

    def test_each_lane_row_carries_the_resolvers_display_name_and_falls_back_to_its_label(self):
        """Slice 3 (kittrial-5bb.416): display only, from the task list's own resolver.

        A lane whose actor is a known account reads as its display name; a lane
        whose actor no registry knows keeps its lane label. The name is never
        used for any authority or matching decision: only the lane and actor
        fields scope the board.
        """
        self.plant_coordination(operators=[self.ids['olive']])
        every = self.lanes(self.olive).data
        carl = self.lane_row(every, self.ids['carl'])
        dana = self.lane_row(every, self.ids['dana'])
        self.assertEqual('carl', carl['display_name'])
        self.assertEqual('dana', dana['display_name'])
        # An actor no name registry knows keeps its lane label, not another name.
        names = self.service.actor_names(['session-unknown-actor-1'])
        self.assertEqual({'session-unknown-actor-1': 'session-unknown-actor-1'}, dict(names))

    def held_entry(self, payload, task_id):
        for row in payload['items']:
            for entry in row['held']:
                if entry['task'] == task_id:
                    return row, entry
        raise AssertionError('task %s is on no lane: %r' % (task_id, payload['items']))

    def plant_fault(self, task_id, actor, reason='the merge slot is stuck', age_seconds=600):
        """Plant a checkpoint and a needs-investigation record, as the checkpoint writer would."""
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        comments = self.backend.state['tasks'][task_id].setdefault('comments', [])
        comments.append({'id': 'comment_fault_checkpoint', 'issue_id': task_id, 'author': actor,
                         'text': 'a checkpoint', 'created_at': stamp})
        payload = {'schema_version': 1, 'task': task_id, 'checkpoint': 'comment_fault_checkpoint',
                   'state': 'needs-investigation', 'reason': reason}
        comments.append({'id': 'comment_fault_planted', 'issue_id': task_id, 'author': actor,
                         'text': lane_state.PREFIX + canonical_bytes(payload).decode(), 'created_at': stamp})

    def test_a_raised_fault_is_on_the_lane_board_row_for_the_owner_and_the_lane_only(self):
        self.plant_coordination(operators=[self.ids['olive']])
        self.plant_fault(self.carl_task, self.ids['carl'])
        every = self.lanes(self.olive).data
        fault = self.lane_row(every, self.ids['carl'])['needs_investigation']
        self.assertEqual(('comment_fault_planted', 'the merge slot is stuck', self.carl_task),
                         (fault['record'], fault['reason'], fault['task']))
        self.assertGreaterEqual(fault['age_seconds'], 600)
        self.assertIsNone(self.lane_row(every, self.ids['dana'])['needs_investigation'])
        self.assertEqual(1, every['flags']['needs_investigation'])
        own = self.lanes(self.dana).data
        self.assertNotIn('the merge slot is stuck', json.dumps(own))
        mine = self.lane_row(self.lanes(self.carl).data, self.ids['carl'])['needs_investigation']
        self.assertEqual({k: v for k, v in fault.items() if k != 'age_seconds'},
                         {k: v for k, v in mine.items() if k != 'age_seconds'})

    def test_a_holders_wake_time_reaches_the_lanes_entries(self):
        """kittrial-5bb.509: the holder's set wake time is one more declared field.

        The rule itself (the grace, the lane's own newest write) is the board read's,
        tested over ``lanes.read``; here the route answers the fields the page and the
        coordinator wait read. Timestamps are the test's own, never the machine's.
        """
        self.plant_coordination(operators=[self.ids['olive']])
        moment = datetime.now(timezone.utc)
        soon = (moment + timedelta(minutes=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
        just_past = (moment - timedelta(seconds=5)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.plant_declared_wait(self.carl_task, self.ids['carl'], not_before=soon)
        self.plant_declared_wait(self.dana_task, self.ids['dana'], not_before=just_past)
        every = self.lanes(self.olive).data
        _row, entry = self.held_entry(every, self.carl_task)
        self.assertEqual(soon, entry['not_before'])
        self.assertFalse(entry['not_before_due'])
        self.assertFalse(entry['timer_due'])
        # Past its moment but inside the read's 15-minute grace: shown due, not yet the
        # coordinator's trigger.
        _row, entry = self.held_entry(every, self.dana_task)
        self.assertEqual(just_past, entry['not_before'])
        self.assertTrue(entry['not_before_due'])
        self.assertFalse(entry['timer_due'])

    # -- the threshold is the page's argument ----------------------------------
    def test_the_threshold_reaches_the_one_read_and_the_flags_change_with_it(self):
        self.plant_coordination(operators=[self.ids['olive']])
        age = 2 * 86400
        stamp = self.plant_declared_wait(self.carl_task, self.ids['carl'], age_seconds=age)
        instant = datetime.fromisoformat(stamp) + timedelta(seconds=age)
        # The in-process backend passes the service clock to the board on each read.
        clock = patch.object(self.service, '_now', return_value=instant.timestamp())
        clock.start()
        self.addCleanup(clock.stop)

        narrow = self.lanes(self.olive)
        self.assertEqual(200, narrow.status, narrow.data)
        narrow = narrow.data
        self.assertEqual(15, narrow['idle_minutes'])          # the read's own default
        row, entry = self.held_entry(narrow, self.carl_task)
        self.assertEqual('waiting-on-coordinator', entry['state'])
        self.assertEqual('coordinator', entry['waiting_on'])
        self.assertFalse(entry['inferred'])
        self.assertTrue(entry['declared'])
        self.assertTrue(170000 < entry['state_age_seconds'] < 175000, entry['state_age_seconds'])
        self.assertIn('waiting_too_long', entry['flags'])
        self.assertTrue(row['waiting_too_long'])
        self.assertEqual([self.carl_task], row['flag_tasks']['waiting_too_long'])
        self.assertEqual('lanes-v1', narrow['schema'])

        # The same board read with a wider threshold: the SAME declared state and the SAME
        # age, and no waiting_too_long flag. Nothing on this side decided either.
        wide = self.lanes(self.olive, '?idle_minutes=10080')
        self.assertEqual(200, wide.status, wide.data)
        wide = wide.data
        self.assertEqual(10080, wide['idle_minutes'])
        row, entry = self.held_entry(wide, self.carl_task)
        self.assertEqual('waiting-on-coordinator', entry['state'])
        self.assertEqual(narrow['items'][0]['held'][0]['state_age_seconds'],
                         entry['state_age_seconds'])
        self.assertNotIn('waiting_too_long', entry['flags'])
        self.assertFalse(row['waiting_too_long'])
        self.assertEqual({}, row['flag_tasks'])
        self.assertEqual(0, wide['flags']['waiting_too_long'])
        # A default read and an explicit 15 are the same read.
        self.assertEqual(narrow['flags'], self.lanes(self.olive, '?idle_minutes=15').data['flags'])

    def test_a_threshold_outside_the_reads_range_is_refused_400(self):
        for value in ('0', '10081', 'soon', '15.5', '-3'):
            with self.subTest(idle_minutes=value):
                refused = self.lanes(self.olive, '?idle_minutes=' + value)
                self.assertEqual(400, refused.status, refused.data)
                self.assertIn('idle_minutes', refused.data['error']['message'])
                self.assertIn('1', refused.data['error']['message'])
                self.assertIn('10080', refused.data['error']['message'])
        # A read that names no threshold at all is the read's own default, never a
        # refusal; a blank one is malformed, not the default (kittrial-5bb.389).
        self.assertEqual(200, self.lanes(self.olive).status)

    def test_a_blank_repeated_or_non_digit_threshold_is_refused_400(self):
        for value in ('', '1_5', '+15', '%2015'):
            with self.subTest(idle_minutes=value):
                refused = self.lanes(self.olive, '?idle_minutes=' + value)
                self.assertEqual(400, refused.status, refused.data)
                self.assertIn('idle_minutes', refused.data['error']['message'])
        repeated = self.lanes(self.olive, '?idle_minutes=15&idle_minutes=30')
        self.assertEqual(400, repeated.status, repeated.data)
        self.assertIn('idle_minutes', repeated.data['error']['message'])

    def test_an_owner_sees_every_lane_and_a_contributor_sees_only_their_own(self):
        # The route asks the HOST who an operator is (design section 4), and never the
        # transport: this service calls the endpoint without a bound key.
        self.plant_coordination(operators=[self.ids['olive']])
        every = self.lanes(self.olive)
        self.assertEqual(200, every.status, every.data)
        every = every.data
        self.assertEqual('all', every['scope'])
        self.assertEqual({self.ids['carl'], self.ids['dana']},
                         {row['actor'] for row in every['items']})
        self.assertIn(self.carl_task, [entry['task'] for row in every['items']
                                       for entry in row['held']])

        own = self.lanes(self.carl)
        self.assertEqual(200, own.status, own.data)
        own = own.data
        self.assertEqual('own', own['scope'])
        self.assertEqual([self.ids['carl']], [row['actor'] for row in own['items']])
        self.assertEqual([self.carl_task],
                         [entry['task'] for row in own['items'] for entry in row['held']])
        self.assertNotIn(self.ids['dana'], json.dumps(own))
        self.assertEqual(1, own['total'])

    def test_an_actor_of_a_listed_operators_principal_reads_every_lane_too(self):
        # The second half of the kit's ONE operator definition: an actor the project's
        # registry gives to a listed operator's principal. The owners map is read from the
        # same host answer, so the route cannot judge it differently from the endpoint.
        self.plant_coordination(
            operators=['session-op'],
            sessions=[{'actor': 'session-op', 'name': 'op-lane', 'principal': 'person:olive'},
                      {'actor': self.ids['olive'], 'name': 'olive-lane', 'principal': 'person:olive'}])
        every = self.lanes(self.olive)
        self.assertEqual(200, every.status, every.data)
        self.assertEqual('all', every.data['scope'])
        self.assertEqual(2, every.data['total'])

    def test_a_host_that_cannot_say_who_is_an_operator_still_reads_by_project_role(self):
        # No ``host_coordination`` at all (the disposable backend has no host): the operator
        # basis is lost, never widened; olive's live owner role still reads every lane, and
        # a contributor stays scoped.
        self.assertFalse(hasattr(self.backend, 'host_coordination'))
        wide = self.lanes(self.olive)
        self.assertEqual(200, wide.status, wide.data)
        self.assertEqual(('all', 'project-role'), (wide.data['scope'], wide.data['scope_basis']))
        scoped = self.lanes(self.carl)
        self.assertEqual('own', scoped.data['scope'])

    def test_a_non_member_and_a_member_of_another_project_read_nothing(self):
        planted = self.backend.lanes_read
        asked = []

        def watch(*args, **kwargs):
            asked.append(args)
            return planted(*args, **kwargs)
        self.backend.lanes_read = watch
        # otto owns another project and is no member here: the answer is the answer for a
        # project that does not exist, and the board is not read at all.
        hidden = self.request('GET', '/v1/projects/%s/lanes' % self.project, token=self.otto)
        missing = self.request('GET', '/v1/projects/proj_missing0000/lanes', token=self.otto)
        self.assertEqual(404, hidden.status, hidden.data)
        self.assertEqual(404, missing.status, missing.data)
        self.assertEqual(without_request_id(hidden.data), without_request_id(missing.data))
        self.assertEqual(401, self.request('GET', self.path('/lanes')).status)
        self.assertEqual([], asked)
        # A member of the project is answered from the read, so the watch proves it is called.
        self.assertEqual(200, self.lanes(self.carl).status)
        self.assertEqual(1, len(asked))

    def test_the_page_is_bounded_and_its_cursor_continues_the_same_read(self):
        self.plant_coordination(operators=[self.ids['olive']])
        first = self.lanes(self.olive, '?limit=1')
        self.assertEqual(200, first.status, first.data)
        first = first.data
        self.assertEqual(1, len(first['items']))
        self.assertEqual(2, first['total'])
        self.assertEqual(1, first['next_offset'])
        self.assertTrue(first['next_cursor'])
        second = self.request('GET', self.path('/lanes?limit=1&cursor=%s' % first['next_cursor']),
                              token=self.olive)
        self.assertEqual(200, second.status, second.data)
        second = second.data
        self.assertEqual(1, len(second['items']))
        self.assertNotEqual(first['items'][0]['actor'], second['items'][0]['actor'])
        self.assertIsNone(second['next_offset'])
        self.assertIsNone(second['next_cursor'])
        # A cursor belongs to the query that minted it: another threshold is a stale cursor.
        stale = self.lanes(self.olive, '?limit=1&idle_minutes=30&cursor=%s' % first['next_cursor'])
        self.assertEqual(409, stale.status, stale.data)
        # The read's own bound is the route's: 1..100.
        self.assertEqual(422, self.lanes(self.olive, '?limit=101').status)


class EndpointLanesReadCase(unittest.TestCase):
    """The production backend's request: what travels to the endpoint, unchanged."""

    def setUp(self):
        self.principal = SimpleNamespace(via='session', user_id='usr_alex', credential_id=None,
                                         session_hash='session-hash')

    def backend(self):
        from http_service import EndpointBackend
        requests = []

        class Recording(EndpointBackend):
            def __init__(self):
                # No endpoint process is ever launched: `_endpoint` answers for it below, so
                # the transport's own set-up (paths, the store, the runner) is not needed.
                self.service = SimpleNamespace(_expiry_now=lambda: 12345)

            def _endpoint(self, action, project, actor, args, *rest, **kwargs):
                requests.append({'action': action, 'project': project, 'actor': actor,
                                 'args': list(args), 'extra': kwargs.get('extra'),
                                 'authority': kwargs.get('authority'),
                                 'require_authority': kwargs.get('require_authority')})
                return {'returncode': 0, 'stdout': json.dumps({'schema': 'lanes-v1', 'items': [],
                                                               'total': 0}), 'stderr': ''}
        return Recording(), requests

    def test_the_work_action_carries_the_threshold_and_the_routes_own_scope(self):
        backend, requests = self.backend()
        read = backend.lanes_read('alpha', self.principal,
                                  ['--idle-minutes', '45', '--limit', '10', '--offset', '10'],
                                  'alex', 'own')
        self.assertEqual('lanes-v1', read['schema'])
        self.assertEqual(1, len(requests))
        sent = requests[0]
        self.assertEqual('work', sent['action'])
        self.assertEqual('alpha', sent['project'])
        # The threshold and the page are the read's own arguments, handed on unchanged.
        self.assertEqual(['lanes', '--idle-minutes', '45', '--limit', '10', '--offset', '10'],
                         sent['args'])
        # The route's scope, as the request field the endpoint narrows its own scope to.
        self.assertEqual({'lanes_scope': 'own'}, sent['extra'])
        self.assertEqual('alex', sent['actor'])
        self.assertEqual({'via': 'session', 'user_id': 'usr_alex', 'credential_id': None,
                          'session_hash': 'session-hash', 'project': 'alpha', 'capability': 'read',
                          'now': 12345}, sent['authority'])
        self.assertTrue(sent['require_authority'])

    def test_a_read_that_does_not_answer_a_lanes_payload_is_an_uncertain_read(self):
        backend, _ = self.backend()
        backend._endpoint = lambda *args, **kwargs: {'returncode': 0, 'stdout': '"not an object"',
                                                     'stderr': ''}
        with self.assertRaises(Exception) as raised:
            backend.lanes_read('alpha', self.principal, ['--idle-minutes', '15'], 'alex', 'all')
        self.assertEqual(503, getattr(raised.exception, 'status', None))


@unittest.skipIf(endpoint is None, 'endpoint.py imports fcntl; POSIX only')
class LanesScopeRequestCase(unittest.TestCase):
    """A request may NARROW the endpoint's scope; no request field can widen it."""

    def test_only_the_narrowing_request_is_honoured(self):
        host = endpoint.lanes_scope_for('someone', [], None)
        contributor = endpoint.lanes_scope_for('someone', [], 'a-bound-key')
        operator = endpoint.lanes_scope_for('ops', ['ops'], 'a-bound-key')
        self.assertEqual('all', host)
        self.assertEqual('own', contributor)
        self.assertEqual('all', operator)
        # The web route asks for 'own' explicitly (design section 4).
        self.assertEqual('own', endpoint.lanes_scope_requested(host, 'own'))
        # A request field never widens: 'all', an empty value or nonsense leaves it alone.
        for requested in ('all', '', None, 'ALL', 'any'):
            with self.subTest(requested=requested):
                self.assertEqual('own', endpoint.lanes_scope_requested(contributor, requested))
                self.assertEqual('all', endpoint.lanes_scope_requested(operator, requested))
        # And the endpoint's own callers keep their scope (no field travels with them).
        self.assertEqual('own', endpoint.lanes_scope_requested(contributor, None))


class LanesPageTests(unittest.TestCase):
    """The board on its own Lanes page under Node (kittrial-5bb.416 slice 3).

    The overview no longer embeds the board: it links to the Lanes page, which
    composes the same lanesPanel. The server's display_name text heads each row;
    a lane the server could not name would fall back to its lane label.
    """

    def test_late_lane_renders_recorded_and_effective_dates(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        import test_http_web
        done = test_http_web.run_node_module(
            self, node, 'await import(process.argv[1])',
            (KIT / 'tests' / 'web_lanes_page.mjs').as_uri(),
            (KIT / 'tests' / 'web_dom_shim.mjs').as_uri(),
            (KIT / 'web' / 'js' / 'api.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'project.js').as_uri(), 'deadlines')
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        times = json.loads(done.stdout.strip().splitlines()[-1])
        recorded = '2026-10-13T12:00:00Z'
        effective = '2026-10-12T00:00:00+00:00'
        for key in ('late', 'open'):
            with self.subTest(key=key):
                self.assertIn(['recorded deadline', recorded], times[key])
                self.assertIn(['effective deadline', effective], times[key])
        self.assertIn(['recorded deadline', recorded], times['recorded-only'])
        self.assertFalse(any(label == 'effective deadline' for label, _ in times['recorded-only']))
        for key in ('same', 'unpaired'):
            with self.subTest(key=key):
                self.assertIn(['· expected', effective], times[key])
                self.assertFalse(any('deadline' in (label or '') for label, _ in times[key]))

    def test_the_panel_renders_the_read_and_re_reads_with_a_new_threshold(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        import test_http_web
        done = test_http_web.run_node_module(
            self, node, 'await import(process.argv[1])',
            (KIT / 'tests' / 'web_lanes_page.mjs').as_uri(),
            (KIT / 'tests' / 'web_dom_shim.mjs').as_uri(),
            (KIT / 'web' / 'js' / 'api.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'project.js').as_uri())
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        seen = json.loads(done.stdout.strip().splitlines()[-1])

        # The read the panel issues is the route's, with the threshold it starts from.
        self.assertIn('/v1/projects/alpha/lanes', seen['firstRead'])
        self.assertIn('idle_minutes=15', seen['firstRead'])
        self.assertEqual('15', seen['threshold'])
        # Every lane, with the server's display names heading the rows; the raw lane
        # labels stay beside them as the mono sub, never as the heading.
        self.assertEqual(['lane-a', 'lane-c', 'lane-b'], seen['lanes'])
        self.assertEqual(['alpha-1', 'alpha-3'], seen['taskIds'])
        self.assertEqual(['Ann', 'Cat', 'Bo'], seen['names'])
        text = seen['text']
        # r3: rows read as plain words (never bare slugs): state words, the
        # waited-on name, the shared move sentence, the ages as spans, local
        # times via time() (no raw ISO in the text), the Late chip plus its
        # sentence, and the free lane's line.
        lowered = text.lower()
        for wanted in ('ship the lanes panel', 'an older checkpoint',
                       'waiting for the coordinator', 'coordinator',
                       'deliver a revision', 'read the review'):
            self.assertIn(wanted, lowered, wanted)
        # Plain state words per the state map, never a bare slug in a row.
        for task in seen['tasks']:
            for slug in ('waiting-on-coordinator', 'waiting-on-review', 'waiting-on-user',
                         'waiting_too_long', 'expect_by_passed', 'your_move_idle', 'holder_retired'):
                self.assertNotIn(slug, task, task)
        self.assertNotIn('2026-10-12T00:00:00Z', text)
        self.assertNotIn('2026-10-12T00:00:00+00:00', text)
        for wanted in ('In that state 2 days', 'expected', 'since',
                       'Last wrote', 'Holds nothing'):
            self.assertIn(wanted, text, wanted)
        for wanted in ('waiting for the coordinator', 'coordinator',
                       'deliver a revision', 'read the review'):
            self.assertIn(wanted, lowered, wanted)
        self.assertTrue(any(cell == 'coordinator' for cell in seen['whoActs']), seen['whoActs'])
        # r4 notes item: the 'Name (id)' branch (project.js laneWaitingWords):
        # an entry whose waiting_on_name differs from waiting_on reads as
        # 'Name (id)' in the row text.
        self.assertIn('Carl (coordinator)', text)
        # The ages are the server's, said as spans (2 days for the state, 2 h for the write).
        self.assertIn('In that state 2 days'.lower(), lowered)
        self.assertIn('Last wrote', text)
        self.assertIn('5 min', text)
        # The three flags, each naming the tasks under it, and the free lane said as free.
        flags = seen['flagChips']
        self.assertTrue(any(f == 'waiting_too_long: Waiting too long: alpha-1' for f in flags), flags)
        self.assertTrue(any(f == 'expect_by_passed: Expect-by passed: alpha-1' for f in flags), flags)
        self.assertTrue(any(f == "your_move_idle: Holder's move idle: alpha-3" for f in flags), flags)
        # kittrial-5bb.509: a set wake time reads as the local time it is due, a due one
        # as the Overdue chip -- both from the read's own fields; the page reads no clock,
        # so the raw instants never reach the text.
        self.assertIn('due', lowered)
        self.assertNotIn('2026-10-18T09:30:00Z', text)
        self.assertNotIn('2026-10-17T19:00:00Z', text)
        self.assertEqual(['timer: Overdue'], [f for f in flags if f.startswith('timer:')], flags)
        self.assertTrue(any(f == 'holder_retired: Holder retired: alpha-3' for f in flags), flags)
        self.assertTrue(seen['freeText'], seen['text'])
        self.assertIn('Holds nothing', seen['freeText'][0])
        self.assertIn('5 min', seen['freeText'][0])
        # The threshold input keeps its id inside the folded 'How late is late'
        # section (mock-up lanes.html:77): the r3 fold keeps the hint text too.
        self.assertEqual('15', seen['threshold'])
        self.assertIn('How late is late', seen['text'])
        self.assertIn('idle threshold', seen['text'])
        # The guessed row is marked as guessed; the declared one is not.
        self.assertEqual([None, 'true'], seen['inferredTasks'])
        self.assertEqual(1, len(seen['guessedChips']), seen['guessedChips'])
        self.assertIn('guessed', seen['guessedChips'][0].lower())
        # The counts line names all flags and the threshold that was used.
        self.assertTrue(seen['countsLine'], seen['text'])
        self.assertIn('15 idle minutes', seen['countsLine'][0])
        self.assertIn('1 waiting too long', seen['countsLine'][0])
        self.assertIn('1 holder retired', seen['countsLine'][0])
        # The sentence about what this viewer sees comes from the server's scope and basis.
        said = {name: ' '.join(lines) for name, lines in seen['scopeSentences'].items()}
        self.assertIn('you are an installation operator', said['operator'])
        self.assertIn('your role in this project is owner', said['owner'])
        self.assertIn('your role in this project is coordinator', said['coordinator'])
        self.assertIn('holds a coordinator grant in this project', said['grant'])
        self.assertIn('you are a superuser', said['superuser'])
        self.assertNotIn('role in this project', said['superuser'])
        self.assertIn('You see your own lanes; installation operators, project owners and coordinators, '
                      'and agents with a coordinator grant see every lane', said['own'])
        self.assertTrue(said['unknown'].endswith('You see every lane.'), said['unknown'])
        self.assertNotIn('owners and coordinators see every lane.', said['owner'])
        # A raised fault shows its reason as text (never markup), where and how long, and the
        # older open reasons, beside the lane that raised it (kittrial-5bb.398).
        self.assertEqual(1, len(seen['fault']), seen['fault'])
        for wanted in ('Needs investigation', 'the <b>merge</b> slot is stuck', '1 h ago', 'alpha-4', 'alpha-5'):
            self.assertIn(wanted, seen['fault'][0], wanted)
        self.assertEqual(['Earlier open: credentials leaked'], seen['faultEarlier'])
        self.assertEqual(['+3 more earlier open not shown'], seen['faultOmitted'])
        # The board moved off the overview onto its own Lanes page.
        self.assertEqual(1, seen['lanesPageHasPanel'])
        self.assertIn('Lanes', seen['lanesPageText'])
        self.assertEqual(0, seen['overviewHasPanel'])
        self.assertIn('Lanes', seen['overviewText'])
        # Next reads the read's own next page, with the SAME threshold.
        self.assertIn('cursor=', seen['pagedRead'])
        self.assertIn('idle_minutes=15', seen['pagedRead'])
        # A value outside the read's range is refused before any read is issued.
        self.assertIn('1 to 10080', seen['refusedText'])
        self.assertTrue(seen['refusedIssuedNoRead'])
        # A new threshold re-reads from the first page with the new value, and what shows is
        # what that read answered (no flag at 45 minutes).
        self.assertIn('idle_minutes=45', seen['thresholdRead'])
        self.assertNotIn('cursor=', seen['thresholdRead'])
        self.assertIn('45 idle minutes', seen['afterThreshold'])
        self.assertEqual([], [c for c in seen['thresholdChips'] if c.startswith('waiting_too_long')],
                         seen['thresholdChips'])
        # A refused read says why and offers to read again.
        self.assertIn('No access', seen['refusal'])
        self.assertIn('Your access to this project has ended.', seen['refusal'])
        self.assertTrue(seen['refusalHasRetry'])
        # Slice 3 (kittrial-5bb.513): nudge status line as plain text (never innerHTML),
        # no-carrier sentence when carrier_seen is false, button gated on server-computed
        # can_nudge and per-row carrier_seen, closed message/reason lists + 200-char note,
        # and declared-wait confirmation before sending.
        self.assertEqual(3, len(seen['nudgeLines']), seen['nudgeLines'])
        self.assertIn('by <b>Cora</b> (resume): delivered', seen['nudgeLines'][0])
        self.assertIn('by Olive (restart): failed: not at prompt', seen['nudgeLines'][1])
        self.assertIn('by Olive (resume): not deliverable (no carrier seen)', seen['nudgeLines'][2])
        self.assertEqual(0, seen['nudgeBoldTags'])
        self.assertEqual(['No supervisor is running for this lane\u2019s owner, so a nudge cannot be delivered.'],
                         seen['noCarrierLines'])
        self.assertEqual([], seen['nudgeButtonsWhenCannotNudge'])
        self.assertEqual(['session-a', 'session-c'], seen['nudgeButtonsWhenCanNudge'])
        self.assertEqual(['resume', 'restart'], seen['nudgeMessageOptions'])
        self.assertEqual(['stalled-at-prompt', 'api-error', 'lost-wake', 'no-answer', 'other'],
                         seen['nudgeReasonOptions'])
        self.assertEqual('200', seen['nudgeNoteMaxlength'])
        self.assertIn('This lane says it is waiting on coordinator since', seen['nudgeWaitWarning'])
        self.assertIn('Nudge it anyway?', seen['nudgeWaitWarning'])
        self.assertEqual('Confirm that you have read what this lane says it is waiting on before sending.',
                         seen['nudgeUnconfirmedStatus'])
        self.assertEqual(0, seen['nudgeUnconfirmedSent'])
        self.assertEqual({'lane': 'session-a', 'message': 'restart', 'reason': 'api-error',
                          'note': 'model 529 at prompt',
                          'acknowledge_declared_wait': True}, seen['nudgeConfirmedBody'])
        self.assertEqual(0, seen['guessedHasWaitWarning'])
        self.assertEqual({'lane': 'session-c', 'message': 'resume', 'reason': 'stalled-at-prompt'},
                         seen['nudgeGuessedBody'])


import time
import agent_prompts
import nudges
import test_lane_nudge_carrier as carrier_tests


class LanesNudgeSlice3Tests(carrier_tests.CarrierCase):
    """Slice 3 (kittrial-5bb.513): server-computed can_nudge, per-row carrier_seen, and coordinator guide."""

    def test_can_nudge_equals_whether_the_nudge_post_is_accepted_across_principals(self):
        # Carl is a listed installation operator (sees every lane on GET /lanes) without CAP_COORDINATE;
        # self.agent starts without a coordinator grant, then receives one.
        self.plant_coordination(operators=[self.ids['carl']])
        unganted_agent = self.agent
        cases = [
            ('owner', self.tokens['olive'], True),
            ('coordinator', self.tokens['cora'], True),
            ('superuser', self.admin, True),
            ('operator-without-coordinate', self.tokens['carl'], False),
            ('contributor', self.tokens['dave'], False),
            ('viewer', self.tokens['vera'], False),
            ('agent-without-grant', unganted_agent, False),
        ]
        for label, token, expected in cases:
            with self.subTest(who=label):
                self.later(1000)
                read = self.lanes(token)
                self.assertEqual(200, read.status, read.data)
                post = self.nudge(token, self.ids['dave'])
                accepted = (post.status == 201)
                self.assertEqual(expected, accepted, (label, post.status, post.data))
                self.assertIs(read.data.get('can_nudge'), accepted, (label, read.data))

        # Now grant the agent CAP_COORDINATE and verify both flip to True together.
        granted = self.granted_agent()
        self.later(1000)
        read = self.lanes(granted)
        self.assertEqual(200, read.status, read.data)
        post = self.nudge(granted, self.ids['dave'])
        self.assertEqual(201, post.status, post.data)
        self.assertIs(read.data.get('can_nudge'), True)

    def test_carrier_seen_reflects_heartbeat_within_carrier_window_per_lane(self):
        # Freeze the base clock so boundary checks on CARRIER_WINDOW (90 s) are exact.
        base_now = time.time()
        self.shift = 0
        self.service._now = lambda: base_now + self.shift

        # 1. No heartbeat: both rows answer carrier_seen=False.
        initial = self.lanes(self.tokens['olive']).data
        by_actor = {row['actor']: row for row in initial['items']}
        self.assertIs(by_actor[self.ids['carl']]['carrier_seen'], False)
        self.assertIs(by_actor[self.ids['dave']]['carrier_seen'], False)

        # 2. Fresh heartbeat for carl's lane within nudges.CARRIER_WINDOW (90 s):
        # carl is True, dave stays False.
        secret, agent_id = self.carrier('carl')
        beat = self.beat(secret, [self.ids['carl']])
        self.assertEqual(200, beat.status, beat.data)
        self.assertEqual(90, nudges.CARRIER_WINDOW)
        fresh = self.lanes(self.tokens['olive']).data
        by_actor = {row['actor']: row for row in fresh['items']}
        self.assertIs(by_actor[self.ids['carl']]['carrier_seen'], True)
        self.assertIs(by_actor[self.ids['dave']]['carrier_seen'], False)

        # Still inside CARRIER_WINDOW (89 s): carrier_seen stays True.
        self.shift += nudges.CARRIER_WINDOW - 1
        still_fresh = self.lanes(self.tokens['olive']).data
        by_actor = {row['actor']: row for row in still_fresh['items']}
        self.assertIs(by_actor[self.ids['carl']]['carrier_seen'], True)

        # 3. Past CARRIER_WINDOW (91 s > 90 s): heartbeat is stale, carrier_seen is False.
        self.shift += 2
        stale = self.lanes(self.tokens['olive']).data
        by_actor = {row['actor']: row for row in stale['items']}
        self.assertIs(by_actor[self.ids['carl']]['carrier_seen'], False)

        # 4. A fresh heartbeat from a disabled carrier agent does not count as seen.
        self.assertEqual(200, self.beat(secret, [self.ids['carl']]).status)
        self.service.state['agents'][agent_id]['enabled'] = False
        disabled = self.lanes(self.tokens['olive']).data
        by_actor = {row['actor']: row for row in disabled['items']}
        self.assertIs(by_actor[self.ids['carl']]['carrier_seen'], False)

    def test_coordinator_guide_lane_nudge_matches_agent_setup_and_is_coordinator_only(self):
        agent = {'id': 'agent_7', 'name': 'kestrel', 'owner': 'usr_cora'}
        empty_classes = {'review': [], 'integrate': [], 'stale': [], 'unclaimed': [],
                         'claimable': [], 'blocked': [], 'status': []}
        coord_projects = [{'id': 'alpha', 'name': 'Alpha', 'role': 'coordinator',
                           'can_approve': True, 'can_work': True, 'classes': empty_classes}]
        worker_projects = [{'id': 'alpha', 'name': 'Alpha', 'role': 'contributor',
                            'can_approve': False, 'can_work': True, 'classes': empty_classes}]
        coord_prompt = agent_prompts.build_prompt(
            agent, 'Cora Coordinator', coord_projects, '2026-10-17T20:00:00Z', 'https://coord.example')['text']
        self.assertIn(agent_prompts.LANE_NUDGE, coord_prompt)
        worker_prompt = agent_prompts.build_prompt(
            agent, 'Carl Worker', worker_projects, '2026-10-17T20:00:00Z', 'https://coord.example')['text']
        self.assertNotIn(agent_prompts.LANE_NUDGE, worker_prompt)

        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        import test_http_web
        script = """
            const m = await import(process.argv[1]);
            const coordPayload = m.secretlessPayload({
                agent: { id: 'agent_7', name: 'kestrel', owner_display_name: 'Cora',
                         projects: ['alpha'], coordinates: [{ project: 'alpha', effective: true }] },
                setup: {},
            }, 'https://coord.example');
            const workerPayload = m.secretlessPayload({
                agent: { id: 'agent_7', name: 'kestrel', owner_display_name: 'Carl',
                         projects: ['alpha'], coordinates: [] },
                setup: {},
            }, 'https://coord.example');
            console.log(JSON.stringify({
                laneNudge: m.LANE_NUDGE,
                coord: m.agentGuide(coordPayload),
                worker: m.agentGuide(workerPayload),
            }));
        """
        done = test_http_web.run_node_module(
            self, node, script, (KIT / 'web' / 'js' / 'agentSetup.js').as_uri())
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        out = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(agent_prompts.LANE_NUDGE, out['laneNudge'])
        self.assertIn(agent_prompts.LANE_NUDGE, out['coord'])
        self.assertIn('## Nudging a stalled lane', out['coord'])
        self.assertNotIn(agent_prompts.LANE_NUDGE, out['worker'])
        self.assertNotIn('## Nudging a stalled lane', out['worker'])


if __name__ == '__main__':
    unittest.main()
