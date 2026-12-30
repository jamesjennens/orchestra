"""Agent-only lifetime/configuration and stored-expiry rollback foundation (.214).

All accounts/keys/stores are synthetic. Extension/target-account/page coverage is
added with those interfaces; these checks never qualify the complete slice.
"""
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import http_auth
import http_service
import test_http_agents as agents

DAY = 86400
POLICY_PATH = '/v1/admin/agent-credential-policy'


class LifetimeSettings(unittest.TestCase):
    def setUp(self):
        agents.TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='agent-life-', dir=agents.TMP_ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = http_auth.Store(self.root / 'state.json')

    def test_agent_days_do_not_change_worker_session_or_reset_lifetimes(self):
        for days in (1, 30, 90, 366):
            with self.subTest(days=days):
                service = http_auth.Service(self.store, credential_ttl=7, agent_credential_days=days)
                self.assertEqual(days * DAY, service.agent_credential_ttl)
                self.assertEqual(7, service.credential_ttl)
                self.assertEqual(http_auth.SESSION_IDLE_SECONDS, service.session_idle)
                self.assertEqual(http_auth.RESET_TTL_SECONDS, service.reset_ttl)
        self.assertEqual(7, http_auth.Service(self.store, credential_ttl=7).agent_credential_ttl)
        self.assertEqual(30 * DAY, http_auth.Service(self.store).agent_credential_ttl)

    def test_invalid_setting_is_refused_without_mutating_auth_state(self):
        before = copy.deepcopy(self.store.state)
        for value in (None, True, False, 0, -1, 367, 10**1000, 90.0, '90', [], {}):
            with self.subTest(value=repr(value)):
                with self.assertRaisesRegex(ValueError, 'whole number from 1 to 366'):
                    http_auth.Service(self.store, agent_credential_days=value)
                self.assertEqual(before, self.store.state)

    def test_cli_refuses_bad_days_before_opening_any_state(self):
        for value in ('0', '367', '-1', '90.0', 'true'):
            with self.subTest(value=value), mock.patch.object(http_service, 'Store') as opened, \
                    mock.patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as error:
                    http_service.main(['--state', str(self.root / 'never-opened.json'),
                                       '--agent-credential-days', value, '--no-web'])
                self.assertEqual(2, error.exception.code)
                opened.assert_not_called()
        self.assertFalse((self.root / 'never-opened.json').exists())

    def test_expiry_overflow_and_non_finite_clock_are_refused(self):
        service = http_auth.Service(self.store, agent_credential_days=366)
        for stamp in (float('inf'), float('nan'), 1e100, 253402300790.0):
            with self.subTest(stamp=stamp), mock.patch.object(service, '_raw_now', return_value=stamp):
                with self.assertRaises(http_auth.HttpError) as error:
                    service._agent_expiry_metadata(stamp)
                self.assertEqual(422, error.exception.status)
        self.assertFalse(self.store.state['agents'])
        self.assertFalse(self.store.state['credentials'])

    @unittest.skipIf(os.name == 'nt', 'office supervisor uses POSIX fcntl')
    def test_office_setting_validation_and_forwarded_command(self):
        import office_service
        path = self.root / 'office.json'
        for value in (1, 90, 366):
            path.write_text(json.dumps(dict(schema_version=1, agent_credential_days=value)))
            settings = office_service.service_config(path)
            cmd = office_service.web_command(settings, self.root, 9001,
                                              Path('/synthetic/python'), Path('/synthetic/kit/office_service.py'))
            self.assertEqual(value, cmd[cmd.index('--agent-credential-days') + 1])
        for value in (None, True, 0, 367, 90.0, '90'):
            path.write_text(json.dumps(dict(schema_version=1, agent_credential_days=value)))
            with self.subTest(value=value), self.assertRaises(ValueError):
                office_service.service_config(path)

    def launched(self, *options):
        with mock.patch.object(http_service, 'create_server') as create, \
             mock.patch('sys.stderr', new_callable=io.StringIO) as stderr, \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            create.return_value.server_address = ('127.0.0.1', 4321)
            args = ['--state', str(self.store.path), '--backend', 'inprocess', '--no-web', '--port', '4321']
            try:
                exit_code = http_service.main(args + list(options))
            except SystemExit as error:
                exit_code = error.code
        self.assertEqual(0, exit_code, stderr.getvalue())
        return create.call_args[0][0], stderr.getvalue()

    def test_home_launch_flag_selects_profile_without_masking_explicit_thirty(self):
        home, _ = self.launched('--agent-credential-profile', 'home')
        self.assertEqual(('home', 'profile', 365), tuple(home.agent_credential_policy()[k] for k in (
            'profile', 'source', 'agent_credential_days')))
        legacy, _ = self.launched('--agent-credential-profile', 'home', '--agent-credential-days', '30')
        self.assertEqual(('home', 'legacy-launch', 30), tuple(legacy.agent_credential_policy()[k] for k in (
            'profile', 'source', 'agent_credential_days')))

    def test_short_legacy_office_lifetime_uses_capped_warning_bands(self):
        legacy, _ = self.launched('--agent-credential-days', '1')
        moment = legacy._expiry_now()
        key = dict(legacy._agent_expiry_metadata(moment), id='cred_fixture', agent_id='agent_fixture')
        expiry = legacy.agent_credential_expiry_view(key, moment=moment)
        self.assertTrue(expiry['expires_soon'])
        self.assertEqual(1, expiry['agent_credential_warning_days'])
        self.assertEqual(0, expiry['agent_credential_urgent_days'])
        self.assertEqual('warning', expiry['expiry_warning'])

    def test_every_default_lifetime_passes_the_previous_policy_check(self):
        for days in range(1, 367):
            with self.subTest(days=days):
                policy = http_auth.Service(self.store, agent_credential_days=days).agent_credential_policy()
                warning = policy['agent_credential_warning_days']
                urgent = policy['agent_credential_urgent_days']
                self.assertTrue(type(warning) is int and 0 <= warning <= days)
                self.assertTrue(type(urgent) is int and urgent >= 0 and (not urgent or urgent < warning))
                self.assertEqual((min(14, days), min(3, max(0, min(14, days) - 1))), (warning, urgent))

    def test_startup_says_once_when_saved_warnings_are_off(self):
        _, enabled = self.launched()
        self.assertNotIn('Agent credential expiry warnings are off', enabled)
        self.store = http_auth.Store(self.store.path)
        self.store.state['agent_credential_policy'] = dict(
            schema_version=1, profile='office', saved_from='profile',
            agent_credential_days=30, agent_credential_warning_days=0,
            agent_credential_urgent_days=0, agent_credential_extend_all=False,
            revoke_agent_credentials_on_account_change=True)
        self.store.save()
        _, disabled = self.launched()
        self.assertEqual(1, disabled.count('Agent credential expiry warnings are off'))
        self.assertIn('Administration, People & access, Agent credential policy', disabled)

    @unittest.skipIf(os.name == 'nt', 'office supervisor uses POSIX fcntl')
    def test_saved_policy_reports_an_ignored_later_office_override(self):
        import office_service
        cfg = self.root / 'office.json'
        cfg.write_text(json.dumps(dict(schema_version=1, agent_credential_profile='home',
                                       agent_credential_days=90)), encoding='utf-8')
        settings = office_service.service_config(cfg)
        command = office_service.web_command(settings, self.root, 4321,
                                              Path('/synthetic/python'), Path('/synthetic/kit/office_service.py'))
        self.assertEqual('home', command[command.index('--agent-credential-profile') + 1])
        self.store.state['agent_credential_policy'] = dict(schema_version=1, profile='home', saved_from='profile',
            agent_credential_days=365, agent_credential_warning_days=14, agent_credential_urgent_days=3,
            agent_credential_extend_all=True, revoke_agent_credentials_on_account_change=False)
        self.store.save()
        service, stderr = self.launched('--agent-credential-days', '90')
        self.assertEqual(365, service.agent_credential_policy()['agent_credential_days'])
        self.assertIn('stored agent credential policy', stderr)
        self.assertIn('--agent-credential-days', stderr)


class Service90(http_auth.Service):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, agent_credential_days=90, **kwargs)


class AgentLifetimeHttp(agents.AgentHarness):
    def setUp(self):
        with mock.patch.object(agents, 'Service', Service90):
            super().setUp()
        self.tick = [self.store.now()]
        self.start = self.tick[0]
        self.store.clock = lambda: self.tick[0]

    def made(self, name='Long-lived synthetic agent'):
        _, secret, result = self.agent_secret(self.admin_token(), name=name, scopes=['read'])
        credential = self.service.state['credentials'][result['credential']['id']]
        return secret, credential, result

    def test_ninety_day_key_survives_thirty_and_setting_change_does_not_rewrite_it(self):
        secret, credential, result = self.made()
        self.assertEqual(90 * DAY, credential['expires_at'] - self.start)
        self.assertNotIn('issued_raw', credential)
        self.assertEqual(self.start, credential['agent_issued_raw'])
        before = (credential['expires_at'], credential['agent_raw_expires_at'])
        self.service.agent_credential_ttl = DAY
        self.tick[0] = self.start + 31 * DAY
        self.assertEqual(200, self.request('GET', '/v1/sessions/current', token=secret).status)
        self.assertEqual(before, (credential['expires_at'], credential['agent_raw_expires_at']))
        self.tick[0] = self.start + 90 * DAY
        self.assertEqual(401, self.request('GET', '/v1/sessions/current', token=secret).status)
        self.assertEqual(['read'], result['credential']['scopes'])

    def test_default_thirty_day_key_keeps_legacy_raw_stamp(self):
        self.service.agent_credential_ttl = 30 * DAY
        secret, credential, _ = self.made()
        self.assertEqual(self.start, credential['issued_raw'])
        self.assertEqual(30 * DAY, credential['expires_at'] - self.start)
        self.tick[0] = self.start + 30 * DAY
        self.assertEqual(401, self.request('GET', '/v1/sessions/current', token=secret).status)

    def test_raw_deadline_still_expires_auth_when_monotone_floor_is_ahead(self):
        secret, credential, _ = self.made()
        floor = self.start + 1000 * DAY
        with mock.patch.object(self.service, '_expiry_now', return_value=floor):
            credential.update(self.service._agent_expiry_metadata(floor))
            self.tick[0] = self.start + 90 * DAY
            self.assertLess(floor, credential['expires_at'])
            self.assertEqual(401, self.request('GET', '/v1/sessions/current', token=secret).status)

    def test_damaged_agent_raw_deadline_refuses_authentication(self):
        secret, credential, _ = self.made()
        for value in (None, True, float('inf'), float('nan'), 'tomorrow', {}):
            credential['agent_raw_expires_at'] = value
            with self.subTest(value=repr(value)):
                self.assertEqual(401, self.request('GET', '/v1/sessions/current', token=secret).status)

    def test_worker_keys_do_not_take_the_agent_metadata_path(self):
        worker = {'revoked': False, 'agent_id': None, 'issued_raw': self.start,
                  'expires_at': self.start + 90 * DAY,
                  'agent_raw_expires_at': self.start + 90 * DAY}
        self.tick[0] = self.start + 31 * DAY
        self.assertFalse(self.service._credential_live(worker))

    def test_expiry_refusal_precedes_new_agent_or_credential_state(self):
        token = self.admin_token()
        before = (copy.deepcopy(self.service.state['agents']),
                  copy.deepcopy(self.service.state['credentials']))
        with mock.patch.object(self.service, '_agent_expiry_metadata',
                               side_effect=http_auth.invalid('synthetic expiry overflow')):
            result = self.create_agent(token, name='No partial agent')
        self.assertEqual(422, result.status)
        self.assertEqual(before, (self.service.state['agents'], self.service.state['credentials']))

    def test_current_reload_and_actual_old_reader_honour_longer_stored_expiry(self):
        previous = os.environ.get('ORCHESTRA_CREDENTIAL_PREVIOUS_KIT')
        if not previous:
            self.skipTest('set ORCHESTRA_CREDENTIAL_PREVIOUS_KIT to the owned actual released reader')
        previous = Path(previous).resolve()
        self.assertTrue((previous / 'http_auth.py').is_file())
        secret, credential, result = self.made()
        self.tick[0] = self.start + 31 * DAY
        reloaded = http_auth.Service(http_auth.Store(self.store.path, clock=lambda: self.tick[0]),
                                      agent_credential_days=1)
        self.assertEqual(result['agent']['id'], reloaded.authenticate(secret).actor)
        code = ('import json,sys;sys.path.insert(0,sys.argv[1]);from http_auth import Service,Store;'
                'v=json.load(sys.stdin);p=Service(Store(v["state"],clock=lambda:v["now"])).authenticate(v["secret"]);'
                'print(json.dumps({"actor":p.actor,"via":p.via}))')
        payload = dict(state=str(self.store.path), now=self.tick[0], secret=secret)
        child = subprocess.run([sys.executable, '-B', '-c', code, str(previous)],
                               cwd=previous, input=json.dumps(payload), capture_output=True, text=True,
                               env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'), timeout=45)
        self.assertEqual(0, child.returncode, child.stderr)
        answer = json.loads(child.stdout)
        self.assertEqual(dict(actor=result['agent']['id'], via='credential'), answer)
        self.assertNotIn(secret, child.stdout + child.stderr)
        self.assertEqual(credential['token_hash'], reloaded.state['credentials'][credential['id']]['token_hash'])


class HomeCredentialPolicyCase(agents.AgentHarness):
    def setUp(self):
        super().setUp()
        self.service.agent_credential_profile = 'home'
        self.start = self.store.now()
        self.tick = [self.start]
        self.store.clock = lambda: self.tick[0]


class HomeCredentialPolicyHttp(HomeCredentialPolicyCase):
    def assert_home_lifetime(self, response):
        self.assertEqual(201, response.status, response.data)
        stored = self.service.state['credentials'][response.data['credential']['id']]
        self.assertEqual(365 * DAY, stored['expires_at'] - self.start)
        self.assertEqual(365 * DAY, stored['agent_raw_expires_at'] - self.start)
        self.assertEqual(self.start, stored['agent_issued_raw'])

    def test_home_default_create_is_365_days(self):
        made = self.create_agent(self.admin_token(), name='Home first credential', scopes=['read'])
        self.assert_home_lifetime(made)

    def test_home_default_issue_is_365_days(self):
        owner = self.admin_token()
        aid, _, _ = self.agent_secret(owner, scopes=['read'])
        sent = self.request('POST', '/v1/agents/' + aid + '/credentials', {}, token=owner)
        self.assert_home_lifetime(sent)

    def test_home_rotation_uses_365_days(self):
        owner = self.admin_token()
        aid, old_secret, made = self.agent_secret(owner, scopes=['read'])
        path = '/v1/agents/' + aid + '/credentials'
        old_id = made['credential']['id']
        issued = self.request('POST', path, {}, token=owner)
        self.assert_home_lifetime(issued)
        self.assertNotEqual(old_id, issued.data['credential']['id'])
        self.assertEqual(204, self.request('POST', path + '/' + old_id + '/revoke', {}, token=owner).status)
        self.assertEqual(401, self.request('GET', '/v1/agents/me', token=old_secret).status)
        self.assertEqual(200, self.request('GET', '/v1/agents/me', token=issued.data['credential']['secret']).status)


class AgentCredentialPolicyAdminHttp(agents.AgentHarness):
    def policy(self):
        answer = self.request('GET', POLICY_PATH, token=self.admin_token())
        self.assertEqual(200, answer.status, answer.data)
        return answer.data['policy']

    def test_office_effective_policy_preserves_launch_default_and_explicit_override(self):
        baseline = self.policy()
        self.assertEqual('office', baseline['profile'])
        self.assertEqual((30, 14, 3), tuple(baseline[k] for k in (
            'agent_credential_days', 'agent_credential_warning_days', 'agent_credential_urgent_days')))
        self.assertFalse(baseline['agent_credential_extend_all'])
        self.assertTrue(baseline['revoke_agent_credentials_on_account_change'])
        legacy = http_auth.Service(self.store, agent_credential_days=90)
        self.assertEqual(90 * DAY, legacy.agent_credential_ttl)
        self.assertEqual('legacy-launch', legacy.agent_credential_policy()['source'])
        self.assertEqual(90, legacy.agent_credential_policy()['agent_credential_days'])

    def test_warning_boundaries_for_default_lifetime_only_and_saved_policy(self):
        admin = self.admin_token()
        _, secret, made = self.agent_secret(admin, scopes=['read'])
        record = self.service.state['credentials'][made['credential']['id']]
        now = self.store.clock()
        self.store.clock = lambda: now
        situations = (
            ('default', None, (None, 'warning', 'urgent', None)),
            ('legacy launch', None, (None, 'warning', 'urgent', None)),
            ('saved lifetime', {'agent_credential_days': 45}, (None, 'warning', 'urgent', None)),
            ('saved legacy bands', {'agent_credential_days': 30, 'agent_credential_warning_days': 7,
                                    'agent_credential_urgent_days': 0}, (None, None, 'warning', None)),
            ('saved off', {'agent_credential_days': 30, 'agent_credential_warning_days': 0,
                           'agent_credential_urgent_days': 0}, (None, None, None, None)),
        )
        for name, changes, levels in situations:
            if name == 'legacy launch':
                self.service.agent_credential_ttl = 45 * DAY
            if changes is not None:
                saved = self.request('PATCH', POLICY_PATH, dict(changes, reason='Set test policy'), token=admin)
                self.assertEqual(200, saved.status, saved.data)
            for days, level in zip((15, 14, 3, 0), levels):
                with self.subTest(policy=name, days=days):
                    deadline = now + days * DAY
                    record.update(expires_at=deadline, agent_raw_expires_at=deadline)
                    answer = self.request('GET', '/v1/agents/me', token=secret)
                    if days == 0:
                        self.assertEqual(401, answer.status, answer.data)
                    else:
                        self.assertEqual(200, answer.status, answer.data)
                        expiry = answer.data['credential_expiry']
                        self.assertIs(expiry['expires_soon'], level is not None)
                        self.assertEqual(level, expiry['expiry_warning'])

    def test_short_lifetime_can_be_saved_with_the_installation_warning_defaults(self):
        admin = self.admin_token()
        answer = self.request('PATCH', POLICY_PATH, {'reason': 'Save a short lifetime',
            'agent_credential_days': 7}, token=admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual((7, 7, 3), tuple(answer.data['policy'][field] for field in (
            'agent_credential_days', 'agent_credential_warning_days', 'agent_credential_urgent_days')))
        changed = self.request('PATCH', POLICY_PATH, {'reason': 'Enable bulk extension',
            'agent_credential_extend_all': True}, token=admin)
        self.assertEqual(200, changed.status, changed.data)
        self.assertIs(self.request('GET', '/v1/agents?limit=100', token=admin).data['extend_all_expiring'], True)

    def test_previous_release_starts_on_each_saved_lifetime(self):
        previous = os.environ.get('ORCHESTRA_CREDENTIAL_PREVIOUS_KIT')
        if not previous:
            self.skipTest('set ORCHESTRA_CREDENTIAL_PREVIOUS_KIT to the owned actual released reader')
        previous = Path(previous).resolve()
        self.assertTrue((previous / 'http_service.py').is_file())
        admin = self.admin_token()
        code = ('import json,sys; from http_auth import Service,Store; from http_service import InProcessBackend,create_server; '
                'service=Service(Store(sys.argv[1])); '
                'server=create_server(service, InProcessBackend(service), host="127.0.0.1", port=0); server.server_close(); '
                'print(json.dumps(service.agent_credential_policy()))')
        for days in (30, 14, 13, 7, 2, 1, 2, 7, 13, 14, 30, 45):
            with self.subTest(days=days):
                answer = self.request('PATCH', POLICY_PATH, {
                    'reason': 'Check saved policy with the previous reader', 'agent_credential_days': days}, token=admin)
                self.assertEqual(200, answer.status, answer.data)
                # Open a copy so the older server cannot write to the current server's state.
                state = self.tmp_path / 'previous-reader' / 'state.json'
                state.parent.mkdir(exist_ok=True)
                state.write_bytes(self.store.path.read_bytes())
                child = subprocess.run([sys.executable, '-B', '-c', code, str(state)], cwd=previous,
                                       capture_output=True, text=True, timeout=45)
                self.assertEqual(0, child.returncode, child.stderr)
                self.assertEqual(answer.data['policy'], json.loads(child.stdout))

    def test_custom_warning_bands_stay_in_force_and_must_fit_the_lifetime(self):
        admin = self.admin_token()

        def save(**changes):
            return self.request('PATCH', POLICY_PATH, dict(changes, reason='Check custom bands'), token=admin)

        self.assertEqual(200, save(agent_credential_warning_days=10, agent_credential_urgent_days=0).status)
        self.assertEqual(200, save(agent_credential_days=12).status)
        before = self.policy()
        self.assertEqual((10, 0), (before['agent_credential_warning_days'], before['agent_credential_urgent_days']))
        refused = save(agent_credential_days=9)
        self.assertEqual(422, refused.status, refused.data)
        self.assertIn('agent_credential_warning_days must be zero or a whole number up to the lifetime',
                      json.dumps(refused.data))
        self.assertEqual(before, self.policy())
        changed = save(profile='home', agent_credential_days=2)
        self.assertEqual(200, changed.status, changed.data)
        self.assertEqual((2, 1), (changed.data['policy']['agent_credential_warning_days'],
                                  changed.data['policy']['agent_credential_urgent_days']))

    def test_warnings_off_notice_is_superuser_only(self):
        admin = self.admin_token()
        self.create_account(admin, 'warning-notice-member', 'warning-notice-password-1')
        member = self.login('warning-notice-member', 'warning-notice-password-1')[0]
        path = '/v1/agents?limit=100'
        self.assertNotIn('credential_warnings_off', self.request('GET', path, token=admin).data)
        changed = self.request('PATCH', POLICY_PATH, {'reason': 'Turn warnings off',
            'agent_credential_warning_days': 0, 'agent_credential_urgent_days': 0}, token=admin)
        self.assertEqual(200, changed.status, changed.data)
        self.assertIs(self.request('GET', path, token=admin).data['credential_warnings_off'], True)
        ordinary = self.request('GET', path, token=member)
        self.assertEqual(200, ordinary.status, ordinary.data)
        self.assertNotIn('credential_warnings_off', ordinary.data)

    def test_stored_policy_precedes_legacy_cli_and_office_config(self):
        result = self.request('PATCH', POLICY_PATH, {'profile': 'home', 'agent_credential_days': 123,
                                                    'reason': 'Select Home defaults'}, token=self.admin_token())
        self.assertEqual(200, result.status, result.data)
        self.assertEqual(123, result.data['policy']['agent_credential_days'])
        reloaded = http_auth.Service(http_auth.Store(self.store.path), agent_credential_days=90)
        policy = reloaded.agent_credential_policy()
        self.assertEqual(('home', 'stored', 123), (policy['profile'], policy['source'], policy['agent_credential_days']))

    def test_policy_rejects_incoherent_warning_bands_and_non_boolean_switches(self):
        admin = self.admin_token()
        invalid = [
            {'agent_credential_warning_days': 31},
            {'agent_credential_warning_days': 0, 'agent_credential_urgent_days': 1},
            {'agent_credential_warning_days': 3, 'agent_credential_urgent_days': 3},
            {'agent_credential_warning_days': True},
            {'agent_credential_extend_all': 1},
            {'revoke_agent_credentials_on_account_change': 'false'},
        ]
        for changes in invalid:
            with self.subTest(changes=changes):
                answer = self.request('PATCH', POLICY_PATH, dict(changes, reason='Synthetic bounds check'), token=admin)
                self.assertEqual(422, answer.status, answer.data)
                self.assertNotIn('agent_credential_policy', self.service.state)
        answer = self.request('PATCH', POLICY_PATH, {
            'reason': 'Disable both warning bands', 'agent_credential_warning_days': 0,
            'agent_credential_urgent_days': 0}, token=admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(0, answer.data['policy']['agent_credential_warning_days'])

    def test_policy_edit_is_superuser_session_only_and_audits_each_change(self):
        admin = self.admin_token()
        changed = {'profile': 'home', 'agent_credential_warning_days': 15, 'reason': 'Notify owners earlier'}
        reply = self.request('PATCH', POLICY_PATH, changed, token=admin)
        self.assertEqual(200, reply.status, reply.data)
        admin_id = self.admin_user['id']
        entry = next(event for event in self.service.state['audit']
                     if event['action'] == 'agent-credential-policy.update')
        self.assertEqual(admin_id, entry['actor'])
        self.assertEqual(changed['reason'], entry['reason'])
        self.assertEqual({'before': 14, 'after': 15}, entry['changes']['agent_credential_warning_days'])
        self.assertEqual({'before': 'office', 'after': 'home'}, entry['changes']['profile'])
        self.create_account(admin, 'ordinary-policy-member', 'synthetic-password-1')
        member = self.login('ordinary-policy-member', 'synthetic-password-1')[0]
        _, key, _ = self.agent_secret(admin, scopes=['read'])
        saved = copy.deepcopy(self.service.state['agent_credential_policy'])
        for actor in (member, key):
            with self.subTest(actor_type=('person' if actor == member else 'credential')):
                self.assertEqual(403, self.request('GET', POLICY_PATH, token=actor).status)
                self.assertEqual(403, self.request('PATCH', POLICY_PATH, changed, token=actor).status)
                self.assertEqual(saved, self.service.state['agent_credential_policy'])

    def test_legacy_launch_policy_shape_drives_account_change_choice(self):
        self.tick = [self.store.now()]
        self.store.clock = lambda: self.tick[0]
        admin = self.admin_token()
        field = 'revoke_agent_credentials_on_account_change'

        def select(revoke):
            self.service.state['agent_credential_policy'] = dict(
                schema_version=1, profile='home', saved_from='legacy-launch',
                agent_credential_days=90, agent_credential_warning_days=14,
                agent_credential_urgent_days=3, agent_credential_extend_all=True,
                revoke_agent_credentials_on_account_change=revoke)
            self.store.save()

        select(False)
        self.assertIs(False, self.service.agent_credential_policy()[field])
        keep_user = self.create_account(admin, 'legacy-launch-keep', 'legacy-launch-password-1')
        keep_agent = self.create_agent(admin, owner=keep_user, name='Legacy launch keep', scopes=['read'])
        self.assertEqual(201, keep_agent.status, keep_agent.data)
        keep_credential = keep_agent.data['credential']['id']
        kept = self.request('POST', '/v1/accounts/%s/password' % keep_user,
                            {'new_password': 'legacy-launch-password-2'}, token=admin)
        self.assertEqual(200, kept.status, kept.data)
        self.assertFalse(self.service.state['credentials'][keep_credential]['revoked'])
        select(True)
        revoke_user = self.create_account(admin, 'legacy-launch-revoke', 'legacy-launch-password-1')
        revoke_agent = self.create_agent(admin, owner=revoke_user, name='Legacy launch revoke', scopes=['read'])
        self.assertEqual(201, revoke_agent.status, revoke_agent.data)
        revoke_credential = revoke_agent.data['credential']['id']
        revoked = self.request('POST', '/v1/accounts/%s/password' % revoke_user,
                               {'new_password': 'legacy-launch-password-2'}, token=admin)
        self.assertEqual(200, revoked.status, revoked.data)
        self.assertTrue(self.service.state['credentials'][revoke_credential]['revoked'])

    def test_office_policy_refuses_keep_and_normalizes_stored_legacy_choice(self):
        self.tick = [self.store.now()]
        self.store.clock = lambda: self.tick[0]
        admin = self.service.authenticate(self.admin_token())
        field = 'revoke_agent_credentials_on_account_change'
        with self.assertRaises(http_auth.HttpError) as caught:
            self.service.update_agent_credential_policy(
                admin, {'profile': 'office', field: False}, 'Office cannot retain agent credentials')
        self.assertEqual(422, caught.exception.status)
        self.assertEqual('Office always revokes agent credentials on account change (decision kittrial-2cic)',
                         caught.exception.message)
        self.assertNotIn('agent_credential_policy', self.service.state)
        self.service.state['agent_credential_policy'] = dict(
            schema_version=1, profile='office', saved_from='legacy-launch',
            agent_credential_days=30, agent_credential_warning_days=7,
            agent_credential_urgent_days=0, agent_credential_extend_all=False,
            revoke_agent_credentials_on_account_change=False)
        self.store.save()
        effective = self.service.agent_credential_policy()
        self.assertEqual(('stored', 'legacy-launch'), (effective['source'], effective['saved_from']))
        self.assertIs(True, effective[field])
        self.assertIs(False, self.service.state['agent_credential_policy'][field])
        reloaded = http_auth.Service(http_auth.Store(self.store.path, clock=lambda: self.tick[0]))
        self.assertIs(True, reloaded.agent_credential_policy()[field])


if __name__ == '__main__':
    unittest.main()
