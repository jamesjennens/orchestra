"""Interview links, member routes and authority (kittrial-5bb.672, slice 1 step 2).

Every HTTP test runs the real service on a real store behind the real HTTP server on 127.0.0.1,
with a trusted proxy on loopback forwarding ``X-Forwarded-For`` and a clock the test moves. The
endpoint backend's reading of ``interview_links_enabled`` from ``deployment.private.json`` is
tested on its own at the end.

Covers:
  - G1: ``interviews.invite`` on coordinator and owner only (person's session), never contributor,
    never viewer, never an agent credential even with the coordinator grant;
  - the ``interview_links_enabled`` switch (separate from ``invites_enabled``), off by default,
    refusing create/re-issue/start-again/confirm-binding with the one pinned sentence while list,
    read, revoke and "Not them" stay open;
  - create (folder + record in one widening, compensation on failed save, token and check code
    shown once, exact retry 200 without them, G10 no token/code in state file or audit, G8 label
    refusals at the route, archived project refusals);
  - Q2: ``CHECK_CODE_DEFAULT`` as the ONE named default constant, pinned both ways (and unpatched);
  - Q3: ``WHOLE_BRIEF_VISIBLE_TO_GUEST`` is False;
  - Q4: ``can_read_interview`` as the ONE reader rule (inviter, coordinators, owners, superuser;
    not other contributors, outsiders or credentials);
  - list and read (newest first, damaged interview folder reported in ``damaged``, damaged link
    record skipped, ``since``/``limit`` query bounds);
  - revoke (inviter or coordinator/owner, session cleared, folder untouched, 409 already ended,
    a failed save keeps the revocation) and G18 "Not them" (closes the interview FIRST, revokes the
    link, refusing a later re-issue; 409 on a link that never bound);
  - re-issue (old link revoked and saved first, re-issuer becomes the inviter, new check code
    ALWAYS generated even when ``CHECK_CODE_DEFAULT`` is False, 409 on a closed interview, a
    finished link or a second live link; a revoked or expired link is replaced as it is; no
    ``link_id`` only for an interview without any link);
  - "Start again for LABEL" (a closed interview's label and intro in a new interview whose record
    names the old one, a first link that needs a check code whatever the default says);
  - confirm binding (inviter only, bound only, writes folder ``interview.json`` first, then the
    link record, and writes the folder back on a failed save; idempotent when already confirmed;
    a damaged folder changes nothing);
  - R: caps (pending per inviter 20, pending total 200, open per project 30 constant, TTL 1h..7d
    default 72h).
"""
import http.client
import json
import re
import secrets
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import admin
import http_auth
import http_authority
import http_service
import interview_links
import interview_store
from http_auth import Service, Store, now_iso, token_hash, verify_password
from test_authority_save_failure import SaveFails

ADMIN = 'root-admin'
ADMIN_PASSWORD = 'correct-horse-battery-staple'
WHERE = '203.0.113.5'
CODE_PATTERN = re.compile(r'^[0-9]{6}\Z')


class Clock:
    def __init__(self, start=1_700_000_000.0):
        self.t = start
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self.t

    def advance(self, seconds):
        with self._lock:
            self.t += seconds


class MemberInterviewCase(unittest.TestCase):
    """A superuser, an owner ('olive') of north and south, two coordinators ('cora', 'cody') of
    north, a contributor ('carl') and a viewer ('vera') of north, and a non-member ('nora')."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.clock = Clock()
        self.state_path = self.tmp / 'state.json'
        self.files_root = self.tmp / 'projects'
        self.files_root.mkdir()
        self.store = Store(self.state_path, clock=self.clock)
        Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store, public_url='https://kit.example')
        self.backend = http_service.InProcessBackend(self.service)
        self.backend.files_root = str(self.files_root)
        self.backend.interview_links_enabled = True
        self.httpd = http_service.create_server(self.service, self.backend, host='127.0.0.1', port=0,
                                                web_root=None, trusted_proxies=('127.0.0.1/32',))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.port = self.httpd.server_address[1]
        self.ids = {}
        self.admin = self.session(ADMIN, ADMIN_PASSWORD)
        for pid, name in (('north', 'North'), ('south', 'South')):
            status, body = self.call('POST', '/v1/projects', {'project_id': pid, 'name': name}, self.admin)
            self.assertEqual(status, 201, body)
        self.olive = self.person('olive', {'north': 'owner', 'south': 'owner'}, display_name='Olive Owner')
        self.cora = self.person('cora', {'north': 'coordinator'}, display_name='Cora Lee')
        self.cody = self.person('cody', {'north': 'coordinator'}, display_name='Cody Ward')
        self.carl = self.person('carl', {'north': 'contributor'}, display_name='Carl North')
        self.vera = self.person('vera', {'north': 'viewer'}, display_name='Vera View')
        self.nora = self.person('nora', {}, display_name='Nora Outside')

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def call(self, method, path, body=None, token=None, source=WHERE, key=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=120)
        headers = {'X-Forwarded-For': source} if source else {}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if key:
            headers['Idempotency-Key'] = key
        data = None
        if body is not None:
            data = json.dumps(body)
            headers['Content-Type'] = 'application/json'
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
        finally:
            connection.close()

    def session(self, username, password, source='192.0.2.1'):
        status, body = self.call('POST', '/v1/sessions', {'username': username, 'password': password},
                                 source=source)
        self.assertEqual(status, 201, body)
        return body['session']['token']

    def person(self, username, roles, display_name=None):
        payload = {'username': username}
        if display_name is not None:
            payload['display_name'] = display_name
        status, body = self.call('POST', '/v1/accounts', payload, self.admin)
        self.assertEqual(status, 201, body)
        uid = body['id']
        self.ids[username] = uid
        status, issued = self.call('POST', '/v1/accounts/%s/reset' % uid, {}, self.admin,
                                   key='k' + secrets.token_hex(8))
        self.assertEqual(status, 201, issued)
        status, body = self.call('POST', '/v1/accounts/%s/reset/redeem' % uid,
                                 {'reset_value': issued['reset_value'],
                                  'new_password': username + '-password-1'})
        self.assertEqual(status, 200, body)
        for pid, role in roles.items():
            status, body = self.call('PUT', '/v1/projects/%s/members/%s' % (pid, uid),
                                     {'role': role}, self.admin)
            self.assertEqual(status, 200, body)
        return self.session(username, username + '-password-1')

    def create(self, project='north', token=None, expect=201, key=None, **fields):
        body = {'label': 'Desk trader, rates', 'intro': 'We want your view on the morning hand-over.'}
        body.update(fields)
        status, answer = self.call('POST', '/v1/projects/%s/interviews' % project, body,
                                   token=token if token is not None else self.cora, key=key)
        self.assertEqual(status, expect, answer)
        return answer

    def act(self, action, made, token=None, expect=200, key=None, **fields):
        """POST an interview's per-link action; the status is checked and ``(status, answer)`` returned."""
        status, answer = self.call('POST', '/v1/projects/north/interviews/%s/%s' % (made['interview']['id'], action),
                                   dict({'link_id': made['link']['id']}, **fields),
                                   token=token if token is not None else self.cora, key=key)
        self.assertEqual(status, expect, answer)
        return status, answer

    def folder_record(self, made):
        return interview_store.read_interview(self.files_root / 'north', made['interview']['id'])

    def demote(self, username, role='contributor'):
        status, body = self.call('PUT', '/v1/projects/north/members/%s' % self.ids[username],
                                 {'role': role}, token=self.olive)
        self.assertEqual(status, 200, body)

    def mark_bound(self, token, *, confirmed_how=None, confirmed_by=None):
        """Put a pending link record directly into a valid ``bound`` state (bind route is step 3)."""
        digest = token_hash(token)
        with self.service.store.lock:
            record = self.service.state['interview_links'][digest]
            raw = self.service._raw_now()
            moment = self.service._expiry_now()
            record['state'] = 'bound'
            record['bound_at'] = now_iso(self.service._now())
            record['bound_session_hash'] = token_hash(secrets.token_urlsafe(32))
            record['bound_csrf'] = secrets.token_urlsafe(24)
            record['bound_from'] = {'address_group': '203.0.113.0/24', 'browser_family': 'Firefox'}
            record['bound_issued_at'] = moment
            record['bound_issued_raw'] = raw
            record['bound_ttl'] = 24 * 3600
            record['bind_nonce_hash'] = token_hash(secrets.token_urlsafe(16))
            record['bind_nonce_until'] = moment + 120
            if confirmed_how is not None:
                record['binding_confirmed_by'] = confirmed_by or record['inviter']
                record['binding_confirmed_at'] = now_iso(self.service._now())
                record['binding_confirmed_how'] = confirmed_how
            interview_links.check_record(record)
            self.service.store.save()
        return digest

    def granted_agent(self, owner_token=None, project='north'):
        """An agent owned by cora with the coordinator grant in ``project``, verified effective."""
        status, made = self.call('POST', '/v1/agents',
                                 {'name': 'Heron', 'working_directory': '/home/x/Heron',
                                  'projects': [project]},
                                 token=owner_token or self.cora)
        self.assertEqual(status, 201, made)
        agent_id = made['agent']['id']
        secret = made['credential']['secret']
        status, granted = self.call('PUT', '/v1/projects/%s/agents/%s/coordinator' % (project, agent_id),
                                    {}, token=self.olive)
        self.assertEqual(status, 200, granted)
        self.assertIs(granted['coordinator']['effective'], True)
        return secret, agent_id

    def generic(self, status, body):
        return status, body['error']['code'], body['error']['message']

    def audit(self, action):
        return [event for event in self.service.state['audit'] if event['action'] == action]

    def on_disk(self):
        return json.loads(self.state_path.read_text(encoding='utf-8'))


class AuthorityAndG1Tests(MemberInterviewCase):
    """G1: interviews.invite belongs to coordinator and owner person sessions, never credentials."""

    def test_capability_table_places_interviews_invite_on_coordinator_and_owner_only(self):
        cap = http_authority.CAP_INTERVIEWS_INVITE
        self.assertEqual(cap, 'interviews.invite')
        self.assertIn(cap, http_authority.ROLE_CAPABILITIES['coordinator'])
        self.assertIn(cap, http_authority.ROLE_CAPABILITIES['owner'])
        self.assertNotIn(cap, http_authority.ROLE_CAPABILITIES['contributor'])
        self.assertNotIn(cap, http_authority.ROLE_CAPABILITIES['viewer'])
        self.assertNotIn(cap, http_authority.GRANT_CAPABILITIES)
        self.assertNotIn(cap, http_authority.RELEASE_GRANT_CAPABILITIES)
        self.assertIn(cap, http_authority.CREDENTIAL_FORBIDDEN_CAPABILITIES)
        self.assertTrue(all(cap not in held for held in http_authority.SCOPE_CAPABILITIES.values()))

    def test_g1_contributor_viewer_and_granted_agent_refused_while_coordinator_and_owner_succeed(self):
        for who in (self.carl, self.vera):
            status, body = self.call('POST', '/v1/projects/north/interviews',
                                     {'label': 'Desk trader', 'intro': 'Hello'}, token=who)
            self.assertEqual(status, 403, body)
        # Non-member gets 404 (never leaks project existence); anonymous gets 401.
        status, _ = self.call('POST', '/v1/projects/north/interviews',
                              {'label': 'Desk trader', 'intro': 'Hello'}, token=self.nora)
        self.assertEqual(status, 404)
        status, _ = self.call('POST', '/v1/projects/north/interviews',
                              {'label': 'Desk trader', 'intro': 'Hello'})
        self.assertEqual(status, 401)
        status, _ = self.call('GET', '/v1/projects/north/interviews')
        self.assertEqual(status, 401)
        status, _ = self.call('GET', '/v1/projects/north/interviews', token=self.nora)
        self.assertEqual(status, 404)
        status, _ = self.call('GET', '/v1/projects/north/interviews/iv-000000000000', token=self.nora)
        self.assertEqual(status, 404)
        # Coordinator and owner by session succeed.
        first = self.create(token=self.cora, label='Rates desk')
        second = self.create(token=self.olive, label='Credit desk')
        self.assertEqual(first['interview']['label'], 'Rates desk')
        self.assertEqual(second['interview']['label'], 'Credit desk')
        # An agent with the coordinator grant is refused on EVERY member interview route.
        agent_secret, _agent_id = self.granted_agent()
        ivid = first['interview']['id']
        ilid = first['link']['id']
        for method, path, payload in (
            ('POST', '/v1/projects/north/interviews', {'label': 'FX desk', 'intro': 'Hi'}),
            ('GET', '/v1/projects/north/interviews', None),
            ('GET', '/v1/projects/north/interviews/%s' % ivid, None),
            ('POST', '/v1/projects/north/interviews/%s/revoke' % ivid, {'link_id': ilid}),
            ('POST', '/v1/projects/north/interviews/%s/not-them' % ivid, {'link_id': ilid}),
            ('POST', '/v1/projects/north/interviews/%s/reissue' % ivid, {'link_id': ilid}),
            ('POST', '/v1/projects/north/interviews/%s/start-again' % ivid, {}),
            ('POST', '/v1/projects/north/interviews/%s/confirm-binding' % ivid, {'link_id': ilid}),
        ):
            with self.subTest(method=method, path=path):
                status, body = self.call(method, path, payload, token=agent_secret)
                self.assertEqual(status, 403, body)
        # Nothing of that reached the state: one link per made interview.
        self.assertEqual(len(self.service.state['interview_links']), 2)
        self.assertEqual(first['link']['state'], 'pending')


class SwitchTests(MemberInterviewCase):
    """The interview_links_enabled switch is separate from invites_enabled and off by default."""

    def test_in_process_backend_defaults_off_and_is_separate_from_invites(self):
        fresh = http_service.InProcessBackend(self.service)
        self.assertFalse(fresh.interview_links_enabled)
        self.assertFalse(fresh.get_interview_links_enabled())
        self.backend.invites_enabled = True
        self.backend.interview_links_enabled = False
        status, body = self.call('POST', '/v1/projects/north/interviews',
                                 {'label': 'Desk trader', 'intro': 'Hi'}, token=self.cora)
        self.assertEqual(self.generic(status, body),
                         (403, 'interview_links_disabled', interview_links.INTERVIEW_LINKS_OFF))
        self.assertEqual(self.service.state.get('interview_links'), {})
        self.assertFalse((self.files_root / 'north' / interview_store.FOLDER).exists())
        # Turning invites off while interview_links is on still allows interview links.
        self.backend.invites_enabled = False
        self.backend.interview_links_enabled = True
        made = self.create(token=self.cora)
        self.assertEqual(made['link']['state'], 'pending')

    def test_when_off_create_reissue_start_again_and_confirm_refuse_while_list_read_revoke_stay_open(self):
        one = self.create(token=self.cora, label='First person')
        two = self.create(token=self.cora, label='Second person')
        three = self.create(token=self.cora, label='Third person')
        self.mark_bound(three['token'])
        self.backend.interview_links_enabled = False
        # Create, reissue and confirm-binding all refuse with the pinned sentence.
        for path, payload in (
            ('/v1/projects/north/interviews', {'label': 'Fourth', 'intro': 'Hi'}),
            ('/v1/projects/north/interviews/%s/reissue' % one['interview']['id'],
             {'link_id': one['link']['id']}),
            ('/v1/projects/north/interviews/%s/confirm-binding' % three['interview']['id'],
             {'link_id': three['link']['id']}),
        ):
            with self.subTest(path=path):
                status, body = self.call('POST', path, payload, token=self.cora)
                self.assertEqual(self.generic(status, body),
                                 (403, 'interview_links_disabled', interview_links.INTERVIEW_LINKS_OFF))
        # List still answers 200 with enabled=False and the off sentence; read still answers.
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(status, 200, listed)
        self.assertIs(listed['enabled'], False)
        self.assertEqual(listed['off_sentence'], interview_links.INTERVIEW_LINKS_OFF)
        self.assertIs(listed['may_invite'], True)
        self.assertEqual(len(listed['items']), 3)
        status, read = self.call('GET', '/v1/projects/north/interviews/%s' % one['interview']['id'],
                                 token=self.cora)
        self.assertEqual(status, 200, read)
        # Revoke and not-them still work while off.
        status, revoked = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                                    {'link_id': one['link']['id']}, token=self.cora)
        self.assertEqual(status, 200, revoked)
        self.assertEqual(revoked['link']['state'], 'revoked')
        self.mark_bound(two['token'])
        status, closed = self.call('POST', '/v1/projects/north/interviews/%s/not-them' % two['interview']['id'],
                                   {'link_id': two['link']['id']}, token=self.cora)
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed['link']['state'], 'revoked')
        self.assertEqual(self.folder_record(two)['state'], 'closed')
        # Start again is a new link: refused with the same sentence while off.
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % two['interview']['id'],
                                 {}, token=self.cora)
        self.assertEqual(self.generic(status, body),
                         (403, 'interview_links_disabled', interview_links.INTERVIEW_LINKS_OFF))

    def test_backend_without_reader_is_off(self):
        with mock.patch.object(self.backend, 'get_interview_links_enabled', None):
            status, body = self.call('POST', '/v1/projects/north/interviews',
                                     {'label': 'Desk trader', 'intro': 'Hi'}, token=self.cora)
            self.assertEqual(status, 403, body)
            self.assertEqual(body['error']['code'], 'interview_links_disabled')


class EndpointSwitchTests(unittest.TestCase):
    """The endpoint backend reads the switch from deployment.private.json on every request."""

    def backend(self, root):
        fake = types.SimpleNamespace(root=str(root),
                                     CONFIGURATION_UNREADABLE=http_service.EndpointBackend.CONFIGURATION_UNREADABLE)
        fake._read_deployment_setting = lambda fn: http_service.EndpointBackend._read_deployment_setting(fake, fn)
        return lambda: http_service.EndpointBackend.get_interview_links_enabled(fake)

    def test_absent_false_true_and_not_a_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            read = self.backend(root)
            warnings = []
            self.assertIs(read(), False)                                   # no file at all
            self.assertIs(admin.interview_links_enabled(root, warnings=warnings), False)
            self.assertEqual(warnings, [])
            marker = root / 'deployment.private.json'
            for value, expected in ((None, False), (False, False), (True, True), ('yes', False), (1, False), ([], False)):
                with self.subTest(value=value):
                    marker.write_text(json.dumps({} if value is None else {'interview_links_enabled': value}),
                                      encoding='utf-8')
                    self.assertIs(read(), expected)
                    warnings = []
                    self.assertIs(admin.interview_links_enabled(root, warnings=warnings), expected)
                    if value is None or isinstance(value, bool):
                        self.assertEqual(warnings, [])
                    else:
                        self.assertEqual(len(warnings), 1)
                        self.assertIn('interview_links_enabled', warnings[0])
            # A JSON string reads as a string, never as "is true, not true or false".
            warnings = []
            marker.write_text(json.dumps({'interview_links_enabled': 'true'}), encoding='utf-8')
            self.assertIs(admin.interview_links_enabled(root, warnings=warnings), False)
            self.assertIn('interview_links_enabled is "true" (str), not the JSON value true or false',
                          warnings[0])
            # The invites switch does not turn interview links on, nor the other way round.
            marker.write_text(json.dumps({'invites_enabled': True}), encoding='utf-8')
            self.assertIs(read(), False)

    def test_an_unreadable_configuration_is_the_usual_503(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'deployment.private.json').write_text('{not json', encoding='utf-8')
            with self.assertRaises(http_auth.HttpError) as refused:
                self.backend(Path(tmp))()
            self.assertEqual(refused.exception.status, 503)


class CreateAndLabelTests(MemberInterviewCase):
    """Create, stored hashes, G8 labels, G10 no secrets in state/audit, compensation, idempotency."""

    def test_create_writes_folder_and_hashed_state_once_and_exact_retry_omits_secrets(self):
        key = 'create-one-' + secrets.token_hex(6)
        made = self.create(token=self.cora, key=key, label='Desk trader, rates',
                           intro='Tell us how the morning blotter breaks.')
        token = made['token']
        code = made['check_code']
        ivid = made['interview']['id']
        ilid = made['link']['id']
        self.assertIs(made['token_available'], True)
        self.assertEqual(made['path'], '/#/interview/' + token)
        self.assertEqual(made['url'], 'https://kit.example/#/interview/' + token)
        self.assertIn('shown only now', made['note'])
        self.assertRegex(code, CODE_PATTERN)
        link = made['link']
        self.assertIs(link['check_code_needed'], True)
        self.assertEqual(link['interview_id'], ivid)
        self.assertEqual(link['inviter'], self.ids['cora'])
        self.assertEqual(link['inviter_name'], 'Cora Lee')
        self.assertEqual(link['state'], 'pending')
        self.assertEqual(link['label'], 'Desk trader, rates')
        self.assertEqual(link['ttl_hours'], 72)
        self.assertIsNone(link['bound_at'])
        self.assertIsNone(link['revoked_at'])
        self.assertIsNone(link['reissued_from'])
        self.assertIs(link['session'], False)
        self.assertIsNone(link['interviewer'])
        # The link view never carries a secret or a hash of one.
        for secret_key in ('token', 'check_code', 'check_code_hash', 'bound_session_hash', 'bound_csrf',
                           'bind_nonce_hash', 'bind_nonce_until'):
            self.assertNotIn(secret_key, link)
        view = made['interview']
        self.assertEqual(view['links'][0]['id'], ilid)
        self.assertEqual(view['state'], 'open')
        self.assertEqual(view['created_by'], self.ids['cora'])
        self.assertEqual(view['inviter_name'], 'Cora Lee')
        self.assertEqual(view['brief'], '')
        self.assertEqual(view['points'], [])
        self.assertEqual(view['last_sequence'], 0)
        self.assertIsNone(view['binding_confirmed_at'])
        # Never in state['invites']; schema_version stays 1.
        self.assertEqual(self.service.state['schema_version'], 1)
        self.assertFalse(self.service.state.get('invites'))
        # G10: raw token and raw check code appear nowhere in state.json or audit.
        raw_state = self.state_path.read_text(encoding='utf-8')
        self.assertNotIn(token, raw_state)
        self.assertNotIn(code, raw_state)
        digest = token_hash(token)
        stored = self.service.state['interview_links'][digest]
        self.assertEqual(stored['id'], ilid)
        self.assertTrue(verify_password(stored['check_code_hash'], code))
        # Audit holds interviews.create with interview/link ids and no token/code/intro.
        created_events = self.audit('interviews.create')
        self.assertEqual(len(created_events), 1)
        event_text = json.dumps(created_events[0])
        self.assertEqual(created_events[0]['project_id'], 'north')
        self.assertEqual(created_events[0]['reason'], 'interview=%s link=%s' % (ivid, ilid))
        self.assertEqual(created_events[0]['link_id'], ilid)
        self.assertNotIn(token, event_text)
        self.assertNotIn(code, event_text)
        self.assertNotIn('morning blotter', event_text)
        # Folder record matches.
        record = interview_store.read_interview(self.files_root / 'north', ivid)
        self.assertEqual(record['label'], 'Desk trader, rates')
        self.assertEqual(record['intro'], 'Tell us how the morning blotter breaks.')
        self.assertEqual(record['state'], 'open')
        self.assertEqual(record['created_by'], self.ids['cora'])
        # Exact idempotent retry returns 200 without token or check code.
        retry = self.create(token=self.cora, key=key, expect=200, label='Desk trader, rates',
                            intro='Tell us how the morning blotter breaks.')
        self.assertIs(retry['token_available'], False)
        self.assertNotIn('token', retry)
        self.assertNotIn('check_code', retry)
        self.assertNotIn('url', retry)
        self.assertEqual(retry['interview']['id'], ivid)
        self.assertEqual(retry['link']['id'], ilid)
        self.assertEqual(len(self.service.state['interview_links']), 1)
        self.assertEqual(len(self.audit('interviews.create')), 1)

    def test_create_without_public_url_answers_no_link_and_strips_the_intro(self):
        self.service.public_url = None
        made = self.create(token=self.cora, intro='  Padded intro.  ')
        self.assertIsNone(made['url'])
        self.assertEqual(made['path'], '/#/interview/' + made['token'])
        self.assertEqual(made['interview']['intro'], 'Padded intro.')
        self.assertEqual(self.folder_record(made)['intro'], 'Padded intro.')

    def test_g8_label_matching_or_imitating_account_or_role_refused_at_create(self):
        # Also create a disabled account to verify disabled names stay reserved.
        self.person('diana', {}, display_name='Diana Disabled')
        status, body = self.call('POST', '/v1/accounts/%s/disable' % self.ids['diana'], {}, self.admin)
        self.assertEqual(status, 200, body)
        bad_labels = (
            'cora',                 # username
            'CORA',                 # username upper
            'Cora Lee',             # display name
            'cora-lee',             # folded display name
            'diana',                # disabled account username
            'Diana Disabled',       # disabled account username
            '@cora',                # leading @
            '@someone',             # leading @
            'Desk agent',           # role/system word
            'Lead Coordinator',     # role word
            'Project Owner',        # role word
            'System helper',        # system word
            'Invited by Cora',      # "invited by"
            'Line1\nLine2',         # multiline
            '   ',                  # blank
            'x' * 61,               # too long
        )
        for bad in bad_labels:
            with self.subTest(label=bad):
                status, body = self.call('POST', '/v1/projects/north/interviews',
                                         {'label': bad, 'intro': 'Hello'}, token=self.cora)
                self.assertEqual(status, 422, (bad, body))
        # A bad intro is refused the same way (a line break is allowed in an intro; a control
        # character is not), and nothing was made.
        for intro in ('', '   ', 'x' * 601, 5, 'Line1\x07Line2', 'Kind: task-checkpoint-v1\nx'):
            with self.subTest(intro=intro):
                status, body = self.call('POST', '/v1/projects/north/interviews',
                                         {'label': 'Plain label', 'intro': intro}, token=self.cora)
                self.assertEqual(status, 422, (intro, body))
        self.assertFalse(self.service.state.get('interview_links'))
        self.assertEqual(interview_store.list_ids(self.files_root / 'north'), [])

    def test_g_should2_fullwidth_admin_fullwidth_username_and_punctuation_labels_refused_while_substrings_pass(self):
        for bad in ('\uff41\uff44\uff4d\uff49\uff4e', '\uff43\uff4f\uff52\uff41', '---', '\uff20cora'):
            with self.subTest(bad=bad):
                status, body = self.call('POST', '/v1/projects/north/interviews',
                                         {'label': bad, 'intro': 'Hello'}, token=self.cora)
                self.assertEqual(422, status, (bad, body))
        for good in ('Magenta desk', 'Cooperator', 'Badminton club'):
            with self.subTest(good=good):
                made = self.create(token=self.cora, label=good, check_code=False)
                self.assertEqual(good, made['interview']['label'])

    def test_unknown_fields_reserved_key_and_archived_project_refused(self):
        status, body = self.call('POST', '/v1/projects/north/interviews',
                                 {'label': 'Trader', 'intro': 'Hi', 'extra': 1}, token=self.cora)
        self.assertEqual(status, 422, body)
        status, body = self.call('POST', '/v1/projects/north/interviews',
                                 {'label': 'Trader', 'intro': 'Hi'}, token=self.cora, key='service-x')
        self.assertEqual(status, 422, body)
        self.assertFalse(self.service.state.get('interview_links'))
        # Archive north and verify create is refused 409, and re-issue too.
        made = self.create(token=self.cora, label='Before archive')
        status, body = self.call('POST', '/v1/projects/north/archive', {}, token=self.olive)
        self.assertEqual(status, 200, body)
        status, body = self.call('POST', '/v1/projects/north/interviews',
                                 {'label': 'Trader', 'intro': 'Hi'}, token=self.cora)
        self.assertEqual(status, 409, body)
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/reissue' % made['interview']['id'],
                                 {'link_id': made['link']['id']}, token=self.cora)
        self.assertEqual(status, 409, body)
        self.assertEqual(len(self.service.state['interview_links']), 1)

    def test_failed_state_save_takes_the_link_back_and_removes_the_just_created_interview_folder(self):
        # Only the link record's own save fails: the record is in memory when the widening saves.
        with SaveFails(self.store, when=lambda state: bool(state.get('interview_links'))) as fault:
            status, body = self.call('POST', '/v1/projects/north/interviews',
                                     {'label': 'Desk trader', 'intro': 'Hi'}, token=self.cora)
        self.assertEqual(0, fault.count, 'the record\'s own save did not fail')
        self.assertEqual(status, 500, body)
        self.assertEqual(body['error']['code'], 'internal_error')
        self.assertFalse(self.service.state.get('interview_links'))
        self.assertEqual(interview_store.list_ids(self.files_root / 'north'), [])
        self.assertEqual(interview_store.read_index(self.files_root / 'north')['interviews'], {})
        # Nothing is written later either, and no create was committed.
        self.service.store.save()
        self.assertFalse(self.on_disk().get('interview_links'))
        self.assertEqual(self.audit('interviews.create'), [])


class CheckCodeDefaultAndConstantsTests(MemberInterviewCase):
    """Q2 (CHECK_CODE_DEFAULT pinned both ways + unpatched) and Q3 (WHOLE_BRIEF_VISIBLE_TO_GUEST)."""

    def test_q2_unpatched_create_omitting_check_code_produces_one(self):
        made = self.create(token=self.cora)
        self.assertIsNotNone(made['check_code'])
        self.assertRegex(made['check_code'], CODE_PATTERN)
        self.assertIs(made['link']['check_code_needed'], True)
        # The constant is the one default: the route's answer to a list names it.
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(status, 200, listed)
        self.assertEqual(listed['check_code_default'], interview_links.CHECK_CODE_DEFAULT)
        self.assertIs(listed['check_code_default'], True)

    def test_q2_constant_patched_false_and_true(self):
        with mock.patch.object(interview_links, 'CHECK_CODE_DEFAULT', False):
            omitted = self.create(token=self.cora, label='Omitted under False')
            self.assertIsNone(omitted['check_code'])
            self.assertIs(omitted['link']['check_code_needed'], False)
            self.assertIsNone(self.service.state['interview_links'][token_hash(omitted['token'])]['check_code_hash'])
            explicit_on = self.create(token=self.cora, label='Explicit True', check_code=True)
            self.assertRegex(explicit_on['check_code'], CODE_PATTERN)
            self.assertIs(explicit_on['link']['check_code_needed'], True)
        with mock.patch.object(interview_links, 'CHECK_CODE_DEFAULT', True):
            explicit_off = self.create(token=self.cora, label='Explicit False', check_code=False)
            self.assertIsNone(explicit_off['check_code'])
            self.assertIs(explicit_off['link']['check_code_needed'], False)
            omitted_on = self.create(token=self.cora, label='Omitted under True')
            self.assertRegex(omitted_on['check_code'], CODE_PATTERN)
            self.assertIs(omitted_on['link']['check_code_needed'], True)
        # Non-boolean check_code refused.
        for bad in ('yes', 1, 0, [], {}):
            status, body = self.call('POST', '/v1/projects/north/interviews',
                                     {'label': 'Bad flag', 'intro': 'Hi', 'check_code': bad},
                                     token=self.cora)
            self.assertEqual(status, 422, (bad, body))

    def test_q3_whole_brief_constant_is_false(self):
        self.assertIs(interview_links.WHOLE_BRIEF_VISIBLE_TO_GUEST, False)


class CapsAndTtlTests(MemberInterviewCase):
    """R: TTL bounds (1 h..7 d, default 72 h) and pending caps (20/inviter, 200 total, 30 open)."""

    def test_cap_constants_match_design(self):
        self.assertEqual(interview_links.PENDING_MAX_PER_INVITER, 20)
        self.assertEqual(interview_links.PENDING_MAX_TOTAL, 200)
        self.assertEqual(interview_links.OPEN_MAX_PER_PROJECT, 30)
        self.assertEqual(interview_links.DEFAULT_TTL_HOURS, 72)
        self.assertEqual(interview_links.MIN_TTL_HOURS, 1)
        self.assertEqual(interview_links.MAX_TTL_HOURS, 168)

    def test_ttl_hours_default_bounds_and_validation(self):
        default = self.create(token=self.cora, check_code=False)
        self.assertEqual(default['link']['ttl_hours'], 72)
        rec = self.service.state['interview_links'][token_hash(default['token'])]
        self.assertEqual(rec['ttl'], 72 * 3600)
        short = self.create(token=self.cora, ttl_hours=1, check_code=False)
        self.assertEqual(self.service.state['interview_links'][token_hash(short['token'])]['ttl'], 3600)
        long_link = self.create(token=self.cora, ttl_hours=168, check_code=False)
        self.assertEqual(self.service.state['interview_links'][token_hash(long_link['token'])]['ttl'],
                         168 * 3600)
        for bad in (0, -1, 169, True, 1.5, '72'):
            status, body = self.call('POST', '/v1/projects/north/interviews',
                                     {'label': 'Bad ttl', 'intro': 'Hi', 'ttl_hours': bad,
                                      'check_code': False},
                                     token=self.cora)
            self.assertEqual(status, 422, (bad, body))
        # The same rule holds for a re-issue and a start again.
        made = self.create(token=self.cora, label='Ttl on reissue', check_code=False)
        for bad in (0, 169, '24'):
            status, body = self.call('POST', '/v1/projects/north/interviews/%s/reissue' % made['interview']['id'],
                                     {'link_id': made['link']['id'], 'ttl_hours': bad}, token=self.cora)
            self.assertEqual(status, 422, (bad, body))

    def test_pending_per_inviter_cap_20_and_recovery_on_revoke_and_expiry(self):
        made = [self.create(token=self.cora, label='Person %d' % i, ttl_hours=1, check_code=False)
                for i in range(20)]
        # 21st refused 409; another coordinator is not blocked by cora's per-inviter cap.
        status, body = self.call('POST', '/v1/projects/north/interviews',
                                 {'label': 'Person 21', 'intro': 'Hi', 'check_code': False},
                                 token=self.cora)
        self.assertEqual(status, 409, body)
        self.assertIn('20 for one person', body['error']['message'])
        other = self.create(token=self.cody, label='Cody contact', check_code=False)
        self.assertEqual(other['link']['inviter'], self.ids['cody'])
        # The list names the counts.
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(listed['pending'], {'mine': 20, 'mine_limit': 20, 'all': 21, 'all_limit': 200})
        # Revoking one frees a slot for cora.
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % made[0]['interview']['id'],
                              {'link_id': made[0]['link']['id']}, token=self.cora)
        self.assertEqual(status, 200)
        self.create(token=self.cora, label='Person 21 ok', ttl_hours=2, check_code=False)
        # Advancing past the 1 h links' expiry frees their slots too (re-sign in after the idle jump).
        self.clock.advance(3601)
        self.cora = self.session('cora', 'cora-password-1')
        self.create(token=self.cora, label='After expiry', check_code=False)
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(listed['pending']['mine'], 2)
        self.assertEqual([item['links'][0]['state'] for item in listed['items']].count('expired'), 19)

    def test_pending_total_cap_blocks_every_inviter(self):
        with mock.patch.object(interview_links, 'PENDING_MAX_PER_INVITER', 2), \
                mock.patch.object(interview_links, 'PENDING_MAX_TOTAL', 3):
            self.create(token=self.cora, label='A1', check_code=False)
            self.create(token=self.cora, label='A2', check_code=False)
            self.create(token=self.cody, label='B1', check_code=False)
            status, body = self.call('POST', '/v1/projects/north/interviews',
                                     {'label': 'B2', 'intro': 'Hi', 'check_code': False},
                                     token=self.cody)
            self.assertEqual(status, 409, body)
            # The cap counts every project's pending links.
            status, body = self.call('POST', '/v1/projects/south/interviews',
                                     {'label': 'Elsewhere', 'intro': 'Hi', 'check_code': False},
                                     token=self.olive)
            self.assertEqual(status, 409, body)


class ListReadAndReadersTests(MemberInterviewCase):
    """Q4: can_read_interview is the ONE reader rule; list and read filter through it."""

    def test_list_newest_first_and_reader_filtering_including_demoted_inviter(self):
        first = self.create(token=self.cora, label='First person', check_code=False)
        self.clock.advance(10)
        second = self.create(token=self.cody, label='Second person', check_code=False)
        # Coordinator sees both, newest first.
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.olive)
        self.assertEqual(status, 200, listed)
        self.assertEqual([item['id'] for item in listed['items']],
                         [second['interview']['id'], first['interview']['id']])
        self.assertIs(listed['enabled'], True)
        self.assertIsNone(listed['off_sentence'])
        self.assertIs(listed['may_invite'], True)
        self.assertEqual(listed['check_code_default'], interview_links.CHECK_CODE_DEFAULT)
        self.assertEqual(listed['default_ttl_hours'], 72)
        self.assertEqual((listed['min_ttl_hours'], listed['max_ttl_hours']), (1, 168))
        self.assertEqual(listed['pending'], {'mine': 0, 'mine_limit': 20, 'all': 2, 'all_limit': 200})
        self.assertEqual(listed['damaged'], [])
        # A superuser lists them too.
        status, admin_listed = self.call('GET', '/v1/projects/north/interviews', token=self.admin)
        self.assertEqual(status, 200, admin_listed)
        self.assertEqual(len(admin_listed['items']), 2)
        # Ordinary contributor sees none and gets 403 on read.
        status, carl_list = self.call('GET', '/v1/projects/north/interviews', token=self.carl)
        self.assertEqual(status, 200, carl_list)
        self.assertEqual(carl_list['items'], [])
        self.assertIs(carl_list['may_invite'], False)
        status, body = self.call('GET', '/v1/projects/north/interviews/%s' % first['interview']['id'],
                                 token=self.carl)
        self.assertEqual(status, 403, body)
        self.assertEqual(body['error']['message'], interview_links.NOT_A_READER)
        # Demote cora to contributor: cora still sees/reads her own interview, NOT cody's.
        self.demote('cora')
        status, cora_list = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(status, 200, cora_list)
        self.assertEqual([item['id'] for item in cora_list['items']], [first['interview']['id']])
        self.assertIs(cora_list['may_invite'], False)
        status, read_own = self.call('GET', '/v1/projects/north/interviews/%s' % first['interview']['id'],
                                     token=self.cora)
        self.assertEqual(status, 200, read_own)
        self.assertEqual(read_own['interview']['id'], first['interview']['id'])
        status, _ = self.call('GET', '/v1/projects/north/interviews/%s' % second['interview']['id'],
                              token=self.cora)
        self.assertEqual(status, 403)
        # A new interview after the demotion is refused: the demoted inviter is a reader, not an inviter.
        status, _ = self.call('POST', '/v1/projects/north/interviews',
                              {'label': 'After demotion', 'intro': 'Hi'}, token=self.cora)
        self.assertEqual(status, 403)

    def test_read_omits_secrets_and_supports_since_and_limit(self):
        made = self.create(token=self.cora, label='Rates contact')
        ivid = made['interview']['id']
        self.mark_bound(made['token'])
        # Add two lines directly to the store to exercise since/limit.
        project_dir = self.files_root / 'north'
        actor = {'id': self.ids['cora'], 'name': 'Cora Lee', 'role': 'coordinator'}
        interview_store.post_question(project_dir, ivid, 'First question?', 'op-q1', actor)
        interview_store.guest_post(project_dir, ivid, 'answer', 'First answer.', 'op-a1',
                                   made['link']['id'], 'Rates contact (guest, invited by Cora Lee)')
        interview_store.post_question(project_dir, ivid, 'Second question?', 'op-q2', actor)
        status, data = self.call('GET', '/v1/projects/north/interviews/%s' % ivid, token=self.cora)
        self.assertEqual(status, 200, data)
        self.assertEqual([line['sequence'] for line in data['lines']], [1, 2, 3])
        self.assertEqual(data['open_question']['sequence'], 3)
        self.assertEqual(data['last_sequence'], 3)
        self.assertEqual(data['interview']['last_sequence'], 3)
        # No secret fields in link views.
        lv = data['interview']['links'][0]
        for secret_key in ('token', 'check_code', 'check_code_hash', 'bound_session_hash',
                           'bound_csrf', 'bind_nonce_hash'):
            self.assertNotIn(secret_key, lv)
        self.assertIs(lv['session'], True)
        self.assertEqual(lv['state'], 'bound')
        self.assertEqual(lv['bound_from'], {'address_group': '203.0.113.0/24', 'browser_family': 'Firefox'})
        self.assertIsNone(lv['binding_confirmed_at'])
        self.assertNotIn('token', json.dumps(data))
        # since & limit filtering.
        status, paged = self.call('GET', '/v1/projects/north/interviews/%s?since=1&limit=1' % ivid,
                                  token=self.cora)
        self.assertEqual(status, 200, paged)
        self.assertEqual([line['sequence'] for line in paged['lines']], [2])
        self.assertEqual(paged['open_question']['sequence'], 3)
        status, paged = self.call('GET', '/v1/projects/north/interviews/%s?since=3' % ivid, token=self.cora)
        self.assertEqual(status, 200, paged)
        self.assertEqual(paged['lines'], [])
        for query in ('since=-1', 'limit=0', 'limit=501', 'extra=1', 'since=x', 'since=1&since=2', 'limit='):
            with self.subTest(query=query):
                status, _ = self.call('GET', '/v1/projects/north/interviews/%s?%s' % (ivid, query),
                                      token=self.cora)
                self.assertEqual(status, 422)
        # An unknown or malformed interview id is 404, and a damaged folder is 500.
        status, _ = self.call('GET', '/v1/projects/north/interviews/iv-000000000000', token=self.cora)
        self.assertEqual(status, 404)
        status, _ = self.call('GET', '/v1/projects/north/interviews/not-an-id', token=self.cora)
        self.assertEqual(status, 404)
        (project_dir / interview_store.FOLDER / ivid / interview_store.RECORD).write_text('{not json', encoding='utf-8')
        status, body = self.call('GET', '/v1/projects/north/interviews/%s' % ivid, token=self.cora)
        self.assertEqual(status, 500, body)
        self.assertEqual(body['error']['code'], 'damaged')

    def test_damaged_interview_folder_and_damaged_link_record_do_not_break_list(self):
        good = self.create(token=self.cora, label='Good person', check_code=False)
        bad = self.create(token=self.cora, label='Bad person', check_code=False)
        # Corrupt the second interview's record on disk.
        bad_path = self.files_root / 'north' / interview_store.FOLDER / bad['interview']['id'] / interview_store.RECORD
        bad_path.write_text('{not json', encoding='utf-8')
        # Plant a damaged link record in state['interview_links'].
        with self.service.store.lock:
            self.service.state['interview_links']['0' * 64] = {'broken': True}
            self.service.store.save()
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(status, 200, listed)
        self.assertEqual([item['id'] for item in listed['items']], [good['interview']['id']])
        self.assertEqual([entry['id'] for entry in listed['damaged']], [bad['interview']['id']])
        self.assertIn('unreadable', listed['damaged'][0]['problem'])
        # Its link is not ended by id either: the interview's folder is not read, the record is.
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % bad['interview']['id'],
                                 {'link_id': bad['link']['id']}, token=self.cora)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['link']['state'], 'revoked')
        # The damaged record itself is no link: unknown.
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % good['interview']['id'],
                              {'link_id': 'il-000000000000'}, token=self.cora)
        self.assertEqual(status, 404)
        # An inviter who is not a coordinator is not told which interview is damaged.
        self.demote('cora')
        status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
        self.assertEqual(status, 200, listed)
        self.assertEqual([item['id'] for item in listed['items']], [good['interview']['id']])
        self.assertEqual(listed['damaged'], [])

    def test_can_read_interview_direct_contract(self):
        made = self.create(token=self.cora, label='Direct check', check_code=False)
        meta = interview_store.read_interview(self.files_root / 'north', made['interview']['id'])
        # authenticate takes the lock itself; the reader rule takes it again per call.
        cora_p = self.service.authenticate(self.cora)
        cody_p = self.service.authenticate(self.cody)
        carl_p = self.service.authenticate(self.carl)
        vera_p = self.service.authenticate(self.vera)
        nora_p = self.service.authenticate(self.nora)
        admin_p = self.service.authenticate(self.admin)
        link = self.service.state['interview_links'][token_hash(made['token'])]
        read = interview_links.can_read_interview
        self.assertIs(read(self.service, cora_p, 'north', meta, links_of_it=[link]), True)
        self.assertIs(read(self.service, cora_p, 'north', meta), True)
        self.assertIs(read(self.service, cody_p, 'north', meta), True)
        self.assertIs(read(self.service, admin_p, 'north', meta), True)
        self.assertIs(read(self.service, carl_p, 'north', meta, links_of_it=[link]), False)
        self.assertIs(read(self.service, vera_p, 'north', meta), False)
        # Someone outside the project gets the authority's own refusal, not "False".
        with self.assertRaises(http_auth.HttpError) as raised:
            read(self.service, nora_p, 'north', meta)
        self.assertEqual(raised.exception.status, 404)
        # A credential is refused before any right is looked at.
        agent_secret, _agent_id = self.granted_agent()
        agent_p = self.service.authenticate(agent_secret)
        with self.assertRaises(http_auth.HttpError) as raised:
            read(self.service, agent_p, 'north', meta, links_of_it=[link])
        self.assertEqual((raised.exception.status, raised.exception.message), (403, interview_links.PERSON_ONLY))
        with self.assertRaises(http_auth.HttpError):
            read(self.service, None, 'north', meta)
        # A coordinator who is demoted is a reader of what they invited only.
        self.demote('cody')
        cody_p = self.service.authenticate(self.cody)
        self.assertIs(read(self.service, cody_p, 'north', meta), False)
        # The interview's own record keeps the right when its link record is gone.
        with self.service.store.lock:
            del self.service.state['interview_links'][token_hash(made['token'])]
        self.assertIs(read(self.service, cora_p, 'north', meta), True)


class RevokeAndNotThemTests(MemberInterviewCase):
    """Revoke and G18 ('Not them: revoke' closes the interview for good)."""

    def test_revoke_by_demoted_inviter_or_other_coordinator_clears_session_and_leaves_folder_open(self):
        one = self.create(token=self.cora, label='Person one', check_code=False)
        two = self.create(token=self.cora, label='Person two', check_code=False)
        d1 = self.mark_bound(one['token'])
        # Demote cora: cora can still revoke her own link.
        self.demote('cora')
        # Another contributor (carl) or a viewer (vera) gets uniform 404 (g-should1-oracle, matching invites.revoke).
        for who in (self.carl, self.vera):
            status, body = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                                     {'link_id': one['link']['id']}, token=who)
            self.assertEqual(status, 404, body)
            self.assertEqual(body['error']['code'], 'not_found')
        # Cora revokes her own bound link -> session cleared, bound_at kept, folder still open.
        status, res = self.act('revoke', one, token=self.cora)
        self.assertEqual(res['link']['state'], 'revoked')
        self.assertEqual(res['link']['revoked_by'], self.ids['cora'])
        self.assertEqual(res['link']['revoked_by_name'], 'Cora Lee')
        self.assertIs(res['link']['session'], False)
        self.assertIsNotNone(res['link']['bound_at'])
        self.assertEqual(set(res), {'link', 'server_time'})
        rec = self.service.state['interview_links'][d1]
        self.assertIsNone(rec['bound_session_hash'])
        self.assertIsNone(rec['bound_csrf'])
        self.assertIsNone(rec['bind_nonce_hash'])
        self.assertIsNone(rec['bind_nonce_until'])
        self.assertIsNotNone(rec['bound_at'])
        interview_links.check_record(rec)
        self.assertEqual(self.folder_record(one)['state'], 'open')
        # Audit: carl's and vera's uniform 404 refusals, then the committed revocation naming both ids.
        events = self.audit('interviews.revoke')
        self.assertEqual([event['outcome'] for event in events], ['rejected', 'rejected', 'committed'])
        self.assertEqual(events[2]['reason'], 'interview=%s link=%s' % (one['interview']['id'], one['link']['id']))
        self.assertEqual(events[2]['link_id'], one['link']['id'])
        # Revoking again -> 409.
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                              {'link_id': one['link']['id']}, token=self.cora)
        self.assertEqual(status, 409)
        # Another coordinator (cody) can revoke cora's second link; the committed event names both.
        status, res2 = self.act('revoke', two, token=self.cody)
        self.assertEqual(res2['link']['revoked_by'], self.ids['cody'])
        events = self.audit('interviews.revoke')
        self.assertEqual([event['outcome'] for event in events],
                         ['rejected', 'rejected', 'committed', 'rejected', 'committed'])
        self.assertEqual(events[4]['reason'], 'interview=%s link=%s' % (two['interview']['id'], two['link']['id']))

    def test_revoke_malformed_unknown_wrong_interview_or_ended(self):
        one = self.create(token=self.cora, label='One', check_code=False, ttl_hours=1)
        two = self.create(token=self.cora, label='Two', check_code=False)
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                              {'link_id': 'bad-id'}, token=self.cora)
        self.assertEqual(status, 422)
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                              {'link_id': 'il-000000000000'}, token=self.cora)
        self.assertEqual(status, 404)
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                              {'link_id': two['link']['id']}, token=self.cora)
        self.assertEqual(status, 404)
        status, _ = self.call('POST', '/v1/projects/north/interviews/not-an-id/revoke',
                              {'link_id': one['link']['id']}, token=self.cora)
        self.assertEqual(status, 404)
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                              {'link_id': one['link']['id'], 'extra': 1}, token=self.cora)
        self.assertEqual(status, 422)
        # Another project's coordinator cannot reach north's link through their own project's path.
        south_coord = self.person('sam', {'south': 'coordinator'})
        for action in ('revoke', 'not-them', 'reissue', 'confirm-binding'):
            status, _ = self.call('POST', '/v1/projects/south/interviews/%s/%s' % (one['interview']['id'], action),
                                  {'link_id': one['link']['id']}, token=south_coord)
            self.assertEqual(status, 404, action)
        self.assertEqual(self.service.state['interview_links'][token_hash(one['token'])]['state'], 'pending')
        # An expired link is not live: nothing to end (re-sign in after the idle jump).
        self.clock.advance(3601)
        self.cora = self.session('cora', 'cora-password-1')
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % one['interview']['id'],
                                 {'link_id': one['link']['id']}, token=self.cora)
        self.assertEqual(status, 409, body)
        self.assertIn('expired', body['error']['message'])

    def test_revoke_whose_save_fails_is_kept_in_memory_and_audited_unsaved(self):
        made = self.create(token=self.cora, label='Kept person', check_code=False)
        d1 = self.mark_bound(made['token'])
        # Only the revocation's own save fails: the record is revoked in memory when it saves.
        with SaveFails(self.store, when=lambda state: state['interview_links'][d1]['state'] == 'revoked') as fault:
            status, body = self.act('revoke', made, expect=500)
        self.assertEqual(0, fault.count, 'the revocation\'s own save did not fail')
        self.assertEqual(body['error']['code'], 'internal_error')
        # The narrowing keeps its effect in memory and is written with the next save (kittrial-5bb.487).
        self.assertEqual(self.service.state['interview_links'][d1]['state'], 'revoked')
        self.assertEqual(self.on_disk()['interview_links'][d1]['state'], 'bound')
        events = self.audit('interviews.revoke')
        self.assertEqual([(event['outcome'], event['reason']) for event in events],
                         [('committed-unsaved', 'interview=%s' % made['interview']['id'])])
        self.service.store.save()
        self.assertEqual(self.on_disk()['interview_links'][d1]['state'], 'revoked')
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/revoke' % made['interview']['id'],
                              {'link_id': made['link']['id']}, token=self.cora)
        self.assertEqual(status, 409)

    def test_g18_not_them_closes_interview_first_revokes_link_and_blocks_reissue(self):
        made = self.create(token=self.cora, label='Suspicious', check_code=False)
        ivid = made['interview']['id']
        ilid = made['link']['id']
        # A link that never bound has nobody to refuse.
        status, body = self.act('not-them', made, expect=409)
        self.assertEqual(body['error']['message'], interview_links.NOT_BOUND)
        self.assertEqual(self.folder_record(made)['state'], 'open')
        d1 = self.mark_bound(made['token'])
        # Another contributor cannot call not-them (uniform 404, g-should1-oracle).
        status, body = self.act('not-them', made, token=self.carl, expect=404)
        self.assertEqual(body['error']['code'], 'not_found')
        # A coordinator can.
        status, closed = self.act('not-them', made, token=self.cody)
        self.assertEqual(closed['link']['state'], 'revoked')
        self.assertEqual(closed['link']['revoked_by'], self.ids['cody'])
        self.assertEqual(self.folder_record(made)['state'], 'closed')
        rec = self.service.state['interview_links'][d1]
        self.assertIsNone(rec['bound_session_hash'])
        self.assertIsNone(rec['bound_csrf'])
        # The interview stays readable, and closed.
        status, read = self.call('GET', '/v1/projects/north/interviews/%s' % ivid, token=self.cora)
        self.assertEqual(status, 200, read)
        self.assertEqual(read['interview']['state'], 'closed')
        self.assertEqual(read['interview']['links'][0]['state'], 'revoked')
        # Subsequent reissue and confirm on the closed interview are refused 409.
        status, body = self.act('reissue', made, expect=409)
        self.assertEqual(body['error']['message'], interview_links.CLOSED % 'Suspicious')
        status, _ = self.act('confirm-binding', made, expect=409)
        # Not-them again: the link ended already.
        status, _ = self.act('not-them', made, expect=409)
        # Audit recorded interviews.not_them: the refusals by their code, the one change by both ids.
        events = self.audit('interviews.not_them')
        self.assertEqual([(event['outcome'], event['reason']) for event in events],
                         [('rejected', 'conflict'), ('rejected', 'not_found'),
                          ('committed', 'interview=%s link=%s' % (ivid, ilid)), ('rejected', 'conflict')])

    def test_g_should1_uniform_404_on_revoke_not_them_and_reader_gate_before_damaged(self):
        made = self.create(token=self.cora, label='Oracle desk', check_code=False)
        self.mark_bound(made['token'])
        ivid = made['interview']['id']
        for action in ('revoke', 'not-them'):
            existing = self.call('POST', '/v1/projects/north/interviews/%s/%s' % (ivid, action),
                                 {'link_id': made['link']['id']}, token=self.vera)
            absent = self.call('POST', '/v1/projects/north/interviews/%s/%s' % (ivid, action),
                               {'link_id': 'il-000000000000'}, token=self.vera)
            self.assertEqual((404, 'not_found'), (existing[0], existing[1]['error']['code']), action)
            self.assertEqual((404, 'not_found'), (absent[0], absent[1]['error']['code']), action)
            self.assertEqual(existing[1]['error']['message'], absent[1]['error']['message'])
        # Corrupt interview.json: viewer gets 403 NOT_A_READER before 500 damaged; coordinator gets 500 damaged.
        (self.files_root / 'north' / interview_store.FOLDER / ivid / interview_store.RECORD).write_text(
            '{not json', encoding='utf-8')
        v_status, v_body = self.call('GET', '/v1/projects/north/interviews/%s' % ivid, token=self.vera)
        self.assertEqual((403, 'forbidden'), (v_status, v_body['error']['code']))
        c_status, c_body = self.call('GET', '/v1/projects/north/interviews/%s' % ivid, token=self.cora)
        self.assertEqual((500, 'damaged'), (c_status, c_body['error']['code']))

    def test_not_them_on_a_damaged_folder_changes_nothing(self):
        made = self.create(token=self.cora, label='Damaged', check_code=False)
        d1 = self.mark_bound(made['token'])
        (self.files_root / 'north' / interview_store.FOLDER / made['interview']['id'] / interview_store.RECORD).write_text(
            '{not json', encoding='utf-8')
        status, body = self.act('not-them', made, expect=500)
        self.assertEqual(body['error']['code'], 'damaged')
        self.assertEqual(self.service.state['interview_links'][d1]['state'], 'bound')


class ReissueTests(MemberInterviewCase):
    """Re-issue revokes the old link first, makes the re-issuer the new inviter, and ALWAYS needs a check code."""

    def test_reissue_by_other_coordinator_always_issues_check_code_even_when_default_false(self):
        with mock.patch.object(interview_links, 'CHECK_CODE_DEFAULT', False):
            first = self.create(token=self.cora, label='Moving PC', check_code=False)
            self.assertIsNone(first['check_code'])
            d1 = self.mark_bound(first['token'])
            ivid = first['interview']['id']
            ilid = first['link']['id']
            key = 'reissue-' + secrets.token_hex(6)
            status, reissued = self.act('reissue', first, token=self.cody, expect=201, key=key, ttl_hours=24)
            self.assertRegex(reissued['check_code'], CODE_PATTERN)
            self.assertIs(reissued['link']['check_code_needed'], True)
            self.assertEqual(reissued['link']['inviter'], self.ids['cody'])
            self.assertEqual(reissued['link']['inviter_name'], 'Cody Ward')
            self.assertEqual(reissued['link']['reissued_from'], ilid)
            self.assertEqual(reissued['link']['label'], 'Moving PC')
            self.assertEqual(reissued['link']['ttl_hours'], 24)
            self.assertEqual(reissued['link']['state'], 'pending')
            self.assertEqual(reissued['interview']['id'], ivid)
            self.assertEqual(reissued['interview']['state'], 'open')
            self.assertEqual([link['id'] for link in reissued['interview']['links']],
                             [reissued['link']['id'], ilid])
            # Old link is revoked by cody with session cleared; the folder is untouched.
            old = self.service.state['interview_links'][d1]
            self.assertEqual(old['state'], 'revoked')
            self.assertEqual(old['revoked_by'], self.ids['cody'])
            self.assertIsNone(old['bound_session_hash'])
            self.assertEqual(self.folder_record(first)['state'], 'open')
            # Exact retry answers 200 without token or check code.
            status, retry = self.act('reissue', first, token=self.cody, expect=200, key=key, ttl_hours=24)
            self.assertIs(retry['token_available'], False)
            self.assertNotIn('token', retry)
            self.assertNotIn('check_code', retry)
            self.assertEqual(retry['link']['id'], reissued['link']['id'])
            self.assertEqual(len(self.service.state['interview_links']), 2)
            # G10: new token and check code not in state file or audit.
            raw_state = self.state_path.read_text(encoding='utf-8')
            self.assertNotIn(reissued['token'], raw_state)
            self.assertNotIn(reissued['check_code'], raw_state)
            events = self.audit('interviews.reissue')
            self.assertEqual([(event['outcome'], event['reason']) for event in events],
                             [('committed', 'interview=%s link=%s' % (ivid, reissued['link']['id']))])

    def test_demoted_inviter_cannot_reissue_and_a_revoked_link_is_replaced_as_it_is(self):
        first = self.create(token=self.cora, label='Demoted test', check_code=False)
        ivid = first['interview']['id']
        ilid = first['link']['id']
        self.demote('cora')
        status, _ = self.act('reissue', first, token=self.cora, expect=403)
        # Revoke the link; the coordinator who revoked it re-issues it: the old link is left as it is.
        status, revoked = self.act('revoke', first, token=self.cody)
        self.clock.advance(10)
        status, again = self.act('reissue', first, token=self.cody, expect=201)
        old = self.service.state['interview_links'][token_hash(first['token'])]
        self.assertEqual((old['state'], old['revoked_by'], old['revoked_at']),
                         ('revoked', self.ids['cody'], revoked['link']['revoked_at']))
        self.assertEqual(again['link']['reissued_from'], ilid)
        self.assertEqual(again['link']['ttl_hours'], 72)
        self.assertEqual(len(self.service.state['interview_links']), 2)

    def test_reissue_refuses_a_second_live_link_a_foreign_link_and_a_bad_request(self):
        one = self.create(token=self.cora, label='One', check_code=False)
        two = self.create(token=self.cora, label='Two', check_code=False)
        ivid = one['interview']['id']
        # The interview has a live link and link_id is absent: refused, nothing is added.
        status, body = self.act('reissue', one, expect=409, link_id=None)
        self.assertEqual(body['error']['message'], interview_links.HAS_A_LINK)
        status, body = self.act('reissue', one, expect=422, link_id=None, extra=1)
        # Malformed 422, unknown 404, another interview's link 404.
        status, _ = self.act('reissue', one, expect=422, link_id='bad')
        status, _ = self.act('reissue', one, expect=404, link_id='il-000000000000')
        self.act('revoke', one)
        # Re-issued once: the old link may not be re-issued again while the new one is live.
        status, again = self.act('reissue', one, expect=201)
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/reissue' % ivid,
                                 {'link_id': one['link']['id']}, token=self.cora)
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['message'], interview_links.HAS_A_LINK)
        status, _ = self.act('reissue', one, expect=404, link_id=two['link']['id'])
        self.assertEqual(len(self.service.state['interview_links']), 3)
        # The new link itself is re-issued in turn.
        status, third = self.act('reissue', again, expect=201)
        self.assertEqual(third['link']['reissued_from'], again['link']['id'])
        self.assertEqual(len(self.service.state['interview_links']), 4)

    def test_reissue_without_link_id_for_an_interview_without_any_link(self):
        # An orphan interview folder (as after a restore of the web state) takes a first link this way.
        actor = {'id': self.ids['cora'], 'name': 'Cora Lee'}
        orphan = interview_store.create(self.files_root / 'north', actor, 'Orphan person', 'Intro text')
        status, made = self.call('POST', '/v1/projects/north/interviews/%s/reissue' % orphan['id'],
                                 {'ttl_hours': 24}, token=self.cody)
        self.assertEqual(status, 201, made)
        self.assertIsNone(made['link']['reissued_from'])
        self.assertEqual(made['link']['inviter'], self.ids['cody'])
        self.assertEqual(made['link']['label'], 'Orphan person')
        self.assertRegex(made['check_code'], CODE_PATTERN)
        self.assertEqual(made['interview']['id'], orphan['id'])
        self.assertEqual(made['interview']['label'], 'Orphan person')

    def test_reissue_refusal_for_cap_or_taken_label_leaves_live_link_untouched(self):
        first = self.create(token=self.cora, label='Pat', check_code=False)
        d1 = self.mark_bound(first['token'])
        # Pending cap full (0 allowed): re-issuing a bound link is refused 409 without revoking it.
        with mock.patch.object(interview_links, 'PENDING_MAX_PER_INVITER', 0):
            status, _ = self.act('reissue', first, expect=409)
        self.assertEqual(self.service.state['interview_links'][d1]['state'], 'bound')
        # A new account taking the label refuses 422 without revoking the live link.
        self.person('pataccount', {}, display_name='Pat')
        status, body = self.act('reissue', first, expect=422)
        self.assertEqual(body['error']['message'], interview_links.LABEL_TAKEN)
        self.assertEqual(self.service.state['interview_links'][d1]['state'], 'bound')

    def test_reissue_whose_new_save_fails_leaves_the_old_link_revoked_and_hands_out_nothing(self):
        first = self.create(token=self.cora, label='Failing reissue', check_code=False)
        ivid = first['interview']['id']
        ilid = first['link']['id']
        d1 = self.mark_bound(first['token'])
        # Only the new record's own save fails: it is in memory when the widening saves.
        with SaveFails(self.store, when=lambda state: any(
                record.get('reissued_from') == ilid for record in state['interview_links'].values())) as fault:
            status, body = self.act('reissue', first, expect=500)
        self.assertEqual(0, fault.count, 'the new record\'s own save did not fail')
        self.assertEqual(body['error']['code'], 'internal_error')
        # The old link's revocation was saved on its own first; the new link was taken back.
        self.assertEqual(self.service.state['interview_links'][d1]['state'], 'revoked')
        self.assertEqual(self.on_disk()['interview_links'][d1]['state'], 'revoked')
        self.assertEqual(len(self.service.state['interview_links']), 1)
        self.service.store.save()
        self.assertEqual(len(self.on_disk()['interview_links']), 1)
        self.assertEqual(self.audit('interviews.reissue'), [])


class StartAgainTests(MemberInterviewCase):
    """"Start again for LABEL": a new interview with a closed one's label and intro."""

    def test_start_again_makes_a_new_interview_with_the_same_label_and_intro_and_a_check_code_always(self):
        with mock.patch.object(interview_links, 'CHECK_CODE_DEFAULT', False):
            first = self.create(token=self.cora, label='Back on Monday', intro='Same intro', check_code=False)
            self.assertIsNone(first['check_code'])
            self.mark_bound(first['token'])
            self.act('not-them', first)
            ivid = first['interview']['id']
            ilid = first['link']['id']
            key = 'again-' + secrets.token_hex(6)
            status, again = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % ivid,
                                      {'ttl_hours': 24}, token=self.cora, key=key)
            self.assertEqual(status, 201, again)
            new = again['interview']
            self.assertNotEqual(new['id'], ivid)
            self.assertEqual(new['reissued_from'], ivid)
            self.assertEqual((new['label'], new['intro'], new['state']), ('Back on Monday', 'Same intro', 'open'))
            self.assertEqual(new['created_by'], self.ids['cora'])
            # The link is a first link (not a re-issue) and needs a check code whatever the default says.
            self.assertIsNone(again['link']['reissued_from'])
            self.assertRegex(again['check_code'], CODE_PATTERN)
            self.assertIs(again['link']['check_code_needed'], True)
            self.assertEqual(again['link']['ttl_hours'], 24)
            self.assertEqual(again['link']['interview_id'], new['id'])
            self.assertEqual(self.folder_record(again)['reissued_from'], ivid)
            # The old interview stays closed and its link revoked.
            self.assertEqual(self.folder_record(first)['state'], 'closed')
            self.assertEqual(first['link']['id'], ilid)
            self.assertEqual(self.service.state['interview_links'][token_hash(first['token'])]['state'], 'revoked')
            # Exact retry answers 200 without token or check code.
            status, retry = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % ivid,
                                      {'ttl_hours': 24}, token=self.cora, key=key)
            self.assertEqual(status, 200, retry)
            self.assertIs(retry['token_available'], False)
            self.assertNotIn('token', retry)
            self.assertNotIn('check_code', retry)
            self.assertEqual(retry['interview']['id'], new['id'])
            # The list shows the new interview first.
            status, listed = self.call('GET', '/v1/projects/north/interviews', token=self.cora)
            self.assertEqual([item['id'] for item in listed['items']], [new['id'], ivid])
            events = self.audit('interviews.start_again')
            self.assertEqual([(event['outcome'], event['reason']) for event in events],
                             [('committed', 'interview=%s link=%s' % (new['id'], again['link']['id']))])
            # Another coordinator may start again too.
            self.mark_bound(again['token'])
            self.act('not-them', again, token=self.cody)
            status, third = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % new['id'],
                                      {}, token=self.cody)
            self.assertEqual(status, 201, third)
            self.assertEqual(third['interview']['reissued_from'], new['id'])
            self.assertEqual(third['link']['inviter'], self.ids['cody'])

    def test_start_again_refuses_an_open_interview_a_bad_request_and_a_taken_name(self):
        first = self.create(token=self.cora, label='Still open', check_code=False)
        ivid = first['interview']['id']
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % ivid,
                                 {}, token=self.cora)
        self.assertEqual(status, 409, body)
        self.assertIn('open', body['error']['message'])
        for payload in ({'ttl_hours': 0}, {'ttl_hours': 24, 'extra': 1}, {'link_id': first['link']['id']},
                        {'label': 'Other'}):
            with self.subTest(payload=payload):
                status, _ = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % ivid,
                                      payload, token=self.cora)
                self.assertEqual(status, 422)
        status, _ = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % ivid,
                              {}, token=self.carl)
        self.assertEqual(status, 403)
        status, _ = self.call('POST', '/v1/projects/north/interviews/iv-000000000000/start-again',
                              {}, token=self.cora)
        self.assertEqual(status, 404)
        self.assertEqual(len(self.service.state['interview_links']), 1)
        # The label is checked again: an account named since is refused.
        self.mark_bound(first['token'])
        self.act('not-them', first)
        self.person('stillopen', {}, display_name='Someone Else')
        status, body = self.call('POST', '/v1/projects/north/interviews/%s/start-again' % ivid,
                                 {}, token=self.cora)
        self.assertEqual(status, 422, body)
        self.assertEqual(body['error']['message'], interview_links.LABEL_TAKEN)
        self.assertEqual(interview_store.list_ids(self.files_root / 'north'), [first['interview']['id']])


class ConfirmBindingTests(MemberInterviewCase):
    """Confirm binding: inviter only, bound only, folder first then the record, written back together."""

    def test_inviter_confirms_bound_link_writes_folder_and_record_and_is_idempotent(self):
        made = self.create(token=self.cora, label='Bound person', check_code=False)
        ivid = made['interview']['id']
        ilid = made['link']['id']
        # Pending link -> 409.
        status, body = self.act('confirm-binding', made, expect=409)
        self.assertEqual(body['error']['message'], interview_links.NOT_BOUND)
        d1 = self.mark_bound(made['token'])
        # Another coordinator or the owner holds interviews.invite, yet is not the inviter -> 403.
        for other in (self.cody, self.olive):
            status, body = self.act('confirm-binding', made, token=other, expect=403)
            self.assertEqual(body['error']['message'], interview_links.NOT_YOURS_TO_CONFIRM)
        # A contributor does not even hold interviews.invite -> 403.
        status, _ = self.act('confirm-binding', made, token=self.carl, expect=403)
        # Inviter confirms -> 200; both folder and link record stamped with button.
        status, confirmed = self.act('confirm-binding', made)
        self.assertEqual(confirmed['link']['binding_confirmed_by'], self.ids['cora'])
        self.assertEqual(confirmed['link']['binding_confirmed_by_name'], 'Cora Lee')
        self.assertEqual(confirmed['link']['binding_confirmed_how'], 'button')
        first_at = confirmed['link']['binding_confirmed_at']
        self.assertIsNotNone(first_at)
        self.assertEqual(set(confirmed), {'link', 'server_time'})
        rec = self.service.state['interview_links'][d1]
        self.assertEqual(rec['binding_confirmed_by'], self.ids['cora'])
        self.assertEqual(rec['binding_confirmed_how'], 'button')
        self.assertEqual(rec['binding_confirmed_at'], first_at)
        folder = self.folder_record(made)
        self.assertEqual(folder['binding_confirmed_by'], self.ids['cora'])
        self.assertEqual(folder['binding_confirmed_how'], 'button')
        self.assertEqual(folder['binding_confirmed_at'], first_at)
        # Second call later is idempotent and keeps the original timestamp.
        self.clock.advance(60)
        status, again = self.act('confirm-binding', made)
        self.assertEqual(again['link']['binding_confirmed_at'], first_at)
        self.assertEqual(self.folder_record(made)['binding_confirmed_at'], first_at)
        # The read shows it.
        status, read = self.call('GET', '/v1/projects/north/interviews/%s' % ivid, token=self.cora)
        self.assertEqual(read['interview']['binding_confirmed_by'], self.ids['cora'])
        self.assertEqual(read['interview']['binding_confirmed_how'], 'button')
        # Audit recorded interviews.confirm_binding, naming both, once per call.
        events = self.audit('interviews.confirm_binding')
        outcomes = [(event['outcome'], event['reason']) for event in events]
        self.assertEqual(outcomes, [('rejected', 'conflict')] + [('denied', 'forbidden')] * 3 +
                                  [('committed', 'interview=%s link=%s' % (ivid, ilid))] * 2)
        self.assertEqual(events[-1]['link_id'], ilid)
        # A demoted inviter no longer holds interviews.invite, so confirming is refused 403.
        self.demote('cora')
        status, _ = self.act('confirm-binding', made, token=self.cora, expect=403)

    def test_confirm_binding_failed_state_save_restores_the_folder_record(self):
        made = self.create(token=self.cora, label='Compensate person', check_code=False)
        ivid = made['interview']['id']
        d1 = self.mark_bound(made['token'])
        # Only the link record's own save fails: it is stamped in memory when the widening saves.
        with SaveFails(self.store, when=lambda state: state['interview_links'][d1]['binding_confirmed_at'] is not None) \
                as fault:
            status, body = self.act('confirm-binding', made, expect=500)
        self.assertEqual(0, fault.count, 'the record\'s own save did not fail')
        self.assertEqual(body['error']['code'], 'internal_error')
        self.assertIsNone(self.service.state['interview_links'][d1]['binding_confirmed_at'])
        self.service.store.save()
        self.assertIsNone(self.on_disk()['interview_links'][d1]['binding_confirmed_at'])
        folder = self.folder_record(made)
        self.assertIsNone(folder['binding_confirmed_at'])
        self.assertIsNone(folder['binding_confirmed_by'])
        self.assertIsNone(folder['binding_confirmed_how'])
        self.assertEqual(self.audit('interviews.confirm_binding'), [])
        # The next call goes through.
        status, confirmed = self.act('confirm-binding', made)
        self.assertEqual(confirmed['link']['binding_confirmed_how'], 'button')
        self.assertEqual(self.folder_record(made)['binding_confirmed_how'], 'button')

    def test_confirm_binding_refuses_revoked_and_archived(self):
        made = self.create(token=self.cora, label='Revoked person', check_code=False)
        self.mark_bound(made['token'])
        self.act('revoke', made)
        status, _ = self.act('confirm-binding', made, expect=409)
        status, _ = self.act('confirm-binding', made, expect=422, extra=1)
        status, _ = self.act('confirm-binding', made, expect=422, link_id='bad')
        status, _ = self.act('confirm-binding', made, expect=404, link_id='il-000000000000')
        # Bound link in an archived project -> 409 (revoke stays open there).
        made2 = self.create(token=self.cora, label='Archived person', check_code=False)
        self.mark_bound(made2['token'])
        status, _ = self.call('POST', '/v1/projects/north/archive', {}, token=self.olive)
        self.assertEqual(status, 200)
        status, body = self.act('confirm-binding', made2, expect=409)
        self.assertEqual(body['error']['message'], interview_links.ARCHIVED)
        status, _ = self.act('revoke', made2)

    def test_confirm_binding_on_a_damaged_folder_changes_nothing(self):
        # The folder is written first: when it cannot be read the record is left as it was.
        made = self.create(token=self.cora, label='Damaged person', check_code=False)
        digest = self.mark_bound(made['token'])
        (self.files_root / 'north' / interview_store.FOLDER / made['interview']['id'] / interview_store.RECORD).write_text(
            '{not json', encoding='utf-8')
        status, body = self.act('confirm-binding', made, expect=500)
        self.assertEqual(body['error']['code'], 'damaged')
        self.assertIsNone(self.service.state['interview_links'][digest]['binding_confirmed_at'])


class ReplayAuthorityTests(MemberInterviewCase):
    """Gemini M1: every member interview write route checks live authority on keyed replay."""

    def remove_member(self, username):
        status, body = self.call('DELETE', '/v1/projects/north/members/%s' % self.ids[username],
                                 {}, token=self.olive)
        self.assertEqual(status, 200, body)

    def test_m1_replay_create_refused_after_demotion_and_removal(self):
        key = 'replay-create-1'
        body = {'label': 'Replay create', 'intro': 'Topic.'}
        status, made = self.call('POST', '/v1/projects/north/interviews', body, token=self.cora, key=key)
        self.assertEqual(status, 201, made)
        self.demote('cora')
        status, denied = self.call('POST', '/v1/projects/north/interviews', body, token=self.cora, key=key)
        self.assertEqual(status, 403, denied)
        self.assertNotIn('interview', denied)
        self.remove_member('cora')
        status, gone = self.call('POST', '/v1/projects/north/interviews', body, token=self.cora, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('interview', gone)

    def test_m1_replay_post_refused_after_demotion_and_removal(self):
        made = self.create(token=self.cora, label='Replay post', check_code=False)
        path = '/v1/projects/north/interviews/%s/posts' % made['interview']['id']
        body = {'kind': 'question', 'text': 'What changed?'}
        key = 'replay-post-1'
        status, posted = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 201, posted)
        self.demote('cora')
        status, denied = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 403, denied)
        self.assertNotIn('line', denied)
        self.remove_member('cora')
        status, gone = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('line', gone)

    def test_m1_replay_revoke_refused_after_demotion_and_removal(self):
        made = self.create(token=self.cora, label='Replay revoke', check_code=False)
        path = '/v1/projects/north/interviews/%s/revoke' % made['interview']['id']
        body = {'link_id': made['link']['id']}
        key = 'replay-revoke-cody'
        status, res = self.call('POST', path, body, token=self.cody, key=key)
        self.assertEqual(status, 200, res)
        self.demote('cody')
        status, denied = self.call('POST', path, body, token=self.cody, key=key)
        self.assertIn(status, (403, 404), denied)
        self.assertNotIn('link', denied)
        self.remove_member('cody')
        status, gone = self.call('POST', path, body, token=self.cody, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('link', gone)
        # Inviter revoking their own link and then being removed from the project.
        made2 = self.create(token=self.cora, label='Replay revoke own', check_code=False)
        path2 = '/v1/projects/north/interviews/%s/revoke' % made2['interview']['id']
        body2 = {'link_id': made2['link']['id']}
        key2 = 'replay-revoke-cora'
        status, res2 = self.call('POST', path2, body2, token=self.cora, key=key2)
        self.assertEqual(status, 200, res2)
        self.remove_member('cora')
        status, gone2 = self.call('POST', path2, body2, token=self.cora, key=key2)
        self.assertEqual(status, 404, gone2)
        self.assertNotIn('link', gone2)

    def test_m1_replay_not_them_refused_after_demotion_and_removal(self):
        made = self.create(token=self.cora, label='Replay not-them', check_code=False)
        self.mark_bound(made['token'])
        path = '/v1/projects/north/interviews/%s/not-them' % made['interview']['id']
        body = {'link_id': made['link']['id']}
        key = 'replay-notthem-cody'
        status, res = self.call('POST', path, body, token=self.cody, key=key)
        self.assertEqual(status, 200, res)
        self.demote('cody')
        status, denied = self.call('POST', path, body, token=self.cody, key=key)
        self.assertIn(status, (403, 404), denied)
        self.assertNotIn('link', denied)
        self.remove_member('cody')
        status, gone = self.call('POST', path, body, token=self.cody, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('link', gone)

    def test_m1_replay_reissue_refused_after_demotion_and_removal(self):
        made = self.create(token=self.cora, label='Replay reissue', check_code=False)
        path = '/v1/projects/north/interviews/%s/reissue' % made['interview']['id']
        body = {'link_id': made['link']['id']}
        key = 'replay-reissue-1'
        status, res = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 201, res)
        self.demote('cora')
        status, denied = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 403, denied)
        self.assertNotIn('interview', denied)
        self.remove_member('cora')
        status, gone = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('interview', gone)

    def test_m1_replay_start_again_refused_after_demotion_and_removal(self):
        made = self.create(token=self.cora, label='Replay start-again', check_code=False)
        self.mark_bound(made['token'])
        self.act('not-them', made)
        path = '/v1/projects/north/interviews/%s/start-again' % made['interview']['id']
        body = {}
        key = 'replay-start-again-1'
        status, res = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 201, res)
        self.demote('cora')
        status, denied = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 403, denied)
        self.assertNotIn('interview', denied)
        self.remove_member('cora')
        status, gone = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('interview', gone)

    def test_m1_replay_confirm_binding_refused_after_demotion_and_removal(self):
        made = self.create(token=self.cora, label='Replay confirm', check_code=False)
        self.mark_bound(made['token'])
        path = '/v1/projects/north/interviews/%s/confirm-binding' % made['interview']['id']
        body = {'link_id': made['link']['id']}
        key = 'replay-confirm-1'
        status, res = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 200, res)
        # Replaying while still authorized succeeds even if the link is later revoked.
        self.act('revoke', made)
        status, replay_ok = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 200, replay_ok)
        self.demote('cora')
        status, denied = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 403, denied)
        self.assertNotIn('link', denied)
        self.remove_member('cora')
        status, gone = self.call('POST', path, body, token=self.cora, key=key)
        self.assertEqual(status, 404, gone)
        self.assertNotIn('link', gone)


if __name__ == '__main__':
    unittest.main()
