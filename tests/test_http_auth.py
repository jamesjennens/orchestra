"""Unit tests for the HTTP authentication and authorization core.

Disposable synthetic state only: every store is a temp file and every credential a
throwaway value. These tests cover the section 11 unit-test obligations of
``docs/HTTP_TRANSPORT_DESIGN.md``: password-hash policy, session/token expiry and
revocation, role decisions, actor binding, project filters, error redaction and
canonical idempotency keys.
"""
import json
import os
import secrets
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Disposable state stays out of source control (``.runtime/`` is ignored) and inside a
# writable root; some hosted/sandboxed runners deny writes under the OS temp dir.
TMP_ROOT = Path(os.environ.get('ORCHESTRA_TEST_TMP', str(ROOT / '.runtime' / 'test-tmp')))


def unique_dir(prefix):
    """Create a uniquely named directory with default ACLs.

    ``tempfile.mkdtemp`` applies mode 0700, which some sandboxed Windows runners
    translate into an ACL that forbids the process from writing inside it.
    """
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    while True:
        candidate = TMP_ROOT / (prefix + secrets.token_hex(6))
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue

from http_auth import (HttpError, Principal, Service, Store, canonical_json, hash_password,
                       needs_rehash, now_iso, request_hash, token_hash, verify_password)

ADMIN = 'root-admin'
ADMIN_PASSWORD = 'correct-horse-battery-staple'


class Clock:
    """A deterministic clock so expiry can be tested without sleeping."""

    def __init__(self, start=1_700_000_000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds
        return self.t


class AuthCase(unittest.TestCase):
    def setUp(self):
        # Tolerant cleanup: a constrained temp directory must not fail the suite during
        # interpreter shutdown.
        self.tmp_path = unique_dir('auth-')
        self.addCleanup(shutil.rmtree, self.tmp_path, ignore_errors=True)
        self.clock = Clock()
        self.store = Store(self.tmp_path / 'state.json', clock=self.clock)
        self.admin_user = Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store)

    # -- helpers ---------------------------------------------------------------
    def principal_for(self, token):
        return self.service.authenticate(token)

    def make_user(self, username, password):
        """Create an account and set its password with superuser authority."""
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created = self.service.create_user(admin, username)
        self.service.change_password(admin, created['id'], None, password)
        token = self.service.login(username, password)['session_token']
        return created, self.principal_for(token), token

    def make_project(self, principal, name):
        return self.service.create_project(principal, name)['id']

    # -- password verifier -----------------------------------------------------
    def test_password_round_trip_and_policy(self):
        verifier = hash_password('a-good-password')
        self.assertTrue(verify_password(verifier, 'a-good-password'))
        self.assertFalse(verify_password(verifier, 'a-good-passwerd'))
        self.assertFalse(verify_password('garbage', 'a-good-password'))
        self.assertFalse(verify_password(None, 'a-good-password'))
        self.assertFalse(needs_rehash(verifier))

    def test_password_length_is_bounded(self):
        # kittrial-5bb.363: the default minimum is 1, so any non-empty password is enough;
        # empty is still refused, and 1024 stays a bound on the work one request may ask for.
        verifier = hash_password('x')
        self.assertTrue(verify_password(verifier, 'x'))
        for refused in ('', None):
            with self.assertRaises(HttpError) as caught:
                hash_password(refused)
            self.assertEqual(caught.exception.status, 422)
            self.assertEqual('Password must be 1-1024 characters', caught.exception.message)
        with self.assertRaises(HttpError):
            hash_password('x' * 2000)

    def test_a_configured_minimum_is_enforced_and_names_its_range(self):
        with self.assertRaises(HttpError) as caught:
            hash_password('short', minimum=8)
        self.assertEqual('Password must be 8-1024 characters', caught.exception.message)
        self.assertTrue(verify_password(hash_password('12345678', minimum=8), '12345678'))

    def test_the_service_minimum_applies_to_a_change_and_an_explicit_one_character_minimum(self):
        # The default is 5 since kittrial-5bb.547; an installation that sets 1 or 12 keeps it.
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created = self.service.create_user(admin, 'alex')
        with self.assertRaises(HttpError) as caught:
            self.service.change_password(admin, created['id'], None, 'abcd')
        self.assertEqual(422, caught.exception.status)
        self.assertEqual('Password must be 5-1024 characters', caught.exception.message)
        self.service.change_password(admin, created['id'], None, 'abcde')
        self.assertTrue(self.service.login('alex', 'abcde')['session_token'])
        one = Service(self.store, password_min_length=1)
        one.change_password(admin, created['id'], None, 'x')
        self.assertTrue(one.login('alex', 'x')['session_token'])
        # A raised setting refuses a shorter password with the configured range, and writes
        # nothing; a password at the new minimum is then accepted.
        service = Service(self.store, password_min_length=8)
        with self.assertRaises(HttpError) as caught:
            service.change_password(admin, created['id'], None, 'short')
        self.assertEqual(422, caught.exception.status)
        self.assertEqual('Password must be 8-1024 characters', caught.exception.message)
        self.assertTrue(verify_password(self.service.state['users'][created['id']]['password'], 'x'))
        service.change_password(admin, created['id'], None, 'long-enough')
        self.assertTrue(self.service.login('alex', 'long-enough')['session_token'])
        twelve = Service(self.store, password_min_length=12)
        with self.assertRaises(HttpError) as caught:
            twelve.change_password(admin, created['id'], None, 'x' * 11)
        self.assertEqual(422, caught.exception.status)
        self.assertEqual('Password must be 12-1024 characters', caught.exception.message)

    def test_a_whitespace_only_password_is_refused_on_every_surface(self):
        # kittrial-5bb.363 item s2 (coordinator decision): a password of nothing but spaces
        # is a mistake, not a choice. The rule is in _validate_password, so every place that
        # sets a password gets the same one sentence, and nothing is written.
        for value in (' ', '   ', '\t', '\n \t'):
            with self.assertRaises(HttpError) as caught:
                hash_password(value)
            self.assertEqual(422, caught.exception.status)
            self.assertEqual('A password cannot be only spaces.', caught.exception.message)
        # This is not a character-set rule: spaces inside a password are still allowed.
        self.assertTrue(verify_password(hash_password('a b'), 'a b'))
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created = self.service.create_user(admin, 'alex')
        with self.assertRaises(HttpError) as caught:
            self.service.change_password(admin, created['id'], None, '   ')
        self.assertEqual('A password cannot be only spaces.', caught.exception.message)
        self.assertIsNone(self.service.state['users'][created['id']].get('password'))
        reset = self.service.issue_reset(admin, created['id'])
        with self.assertRaises(HttpError) as caught:
            self.service.redeem_reset(created['id'], reset['reset_value'], '\t ')
        self.assertEqual('A password cannot be only spaces.', caught.exception.message)
        self.assertIsNone(self.service.state['users'][created['id']].get('password'))

    def test_low_cost_verifier_requests_rehash(self):
        weak = hash_password('a-good-password', n=2 ** 8)
        self.assertTrue(needs_rehash(weak))

    # -- sessions --------------------------------------------------------------
    def test_session_expiry_is_enforced(self):
        _, principal, token = self.make_user('alex', 'alex-password-1')
        self.assertEqual(principal.user_id, self.principal_for(token).user_id)
        self.clock.advance(self.service.session_idle + 1)
        with self.assertRaises(HttpError) as caught:
            self.principal_for(token)
        self.assertEqual(caught.exception.status, 401)

    def test_absolute_lifetime_caps_idle_refresh(self):
        _, _, token = self.make_user('alex', 'alex-password-1')
        # Keep the session busy so idle expiry never fires.
        for _ in range(3):
            self.clock.advance(self.service.session_idle - 1)
            self.principal_for(token)
        self.clock.advance(self.service.session_absolute)
        with self.assertRaises(HttpError):
            self.principal_for(token)

    def test_logout_revokes_the_session(self):
        _, principal, token = self.make_user('alex', 'alex-password-1')
        self.service.logout(principal)
        with self.assertRaises(HttpError) as caught:
            self.principal_for(token)
        self.assertEqual(caught.exception.status, 401)

    def test_disable_revokes_sessions_and_credentials(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created, alex, token = self.make_user('alex', 'alex-password-1')
        # The admin stays an owner, so disabling alex does not remove the project's
        # final owner (that invariant is exercised separately).
        project = self.make_project(admin, 'Alpha')
        self.service.set_member(admin, project, alex.user_id, 'owner')
        credential = self.service.issue_credential(alex, project)['secret']
        self.service.disable_user(admin, created['id'])
        with self.assertRaises(HttpError):
            self.principal_for(token)
        with self.assertRaises(HttpError):
            self.principal_for(credential)

    def test_login_failure_is_uniform_and_throttled(self):
        self.make_user('alex', 'alex-password-1')
        for _ in range(self.service.login_max_attempts):
            with self.assertRaises(HttpError) as caught:
                self.service.login('alex', 'wrong-password')
            self.assertEqual(caught.exception.status, 401)
        with self.assertRaises(HttpError) as caught:
            self.service.login('alex', 'alex-password-1')
        self.assertEqual(caught.exception.status, 429)
        self.clock.advance(301)
        self.assertTrue(self.service.login('alex', 'alex-password-1')['session_token'])

    def test_unknown_user_cannot_be_distinguished(self):
        self.make_user('alex', 'alex-password-1')
        with self.assertRaises(HttpError) as missing:
            self.service.login('nobody', 'whatever-password')
        with self.assertRaises(HttpError) as wrong:
            self.service.login('alex', 'whatever-password')
        self.assertEqual(missing.exception.code, wrong.exception.code)
        self.assertEqual(missing.exception.message, wrong.exception.message)

    # -- accounts and reset ----------------------------------------------------
    def test_only_superuser_creates_accounts(self):
        _, principal, _ = self.make_user('alex', 'alex-password-1')
        with self.assertRaises(HttpError) as caught:
            self.service.create_user(principal, 'mallory')
        self.assertEqual(caught.exception.status, 403)

    def test_bootstrap_refuses_a_second_superuser(self):
        try:
            Service.bootstrap_superuser(self.store, 'second-root', 'another-password')
        except HttpError as error:
            self.assertEqual(error.status, 409)
        else:
            self.fail('a second bootstrap must be refused')

    def test_reset_is_single_use_and_expires(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created, _, old_token = self.make_user('alex', 'alex-password-1')
        issued = self.service.issue_reset(admin, created['id'])
        self.service.redeem_reset(created['id'], issued['reset_value'], 'alex-password-2')
        with self.assertRaises(HttpError):
            self.service.redeem_reset(created['id'], issued['reset_value'], 'alex-password-3')
        # Redeeming revoked the old session and the new password works.
        with self.assertRaises(HttpError):
            self.principal_for(old_token)
        self.assertTrue(self.service.login('alex', 'alex-password-2')['session_token'])
        # A fresh value expires.
        second = self.service.issue_reset(admin, created['id'])
        self.clock.advance(self.service.reset_ttl + 1)
        with self.assertRaises(HttpError):
            self.service.redeem_reset(created['id'], second['reset_value'], 'alex-password-4')

    def test_reissue_invalidates_the_previous_reset(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created, _, _ = self.make_user('alex', 'alex-password-1')
        first = self.service.issue_reset(admin, created['id'])
        self.service.issue_reset(admin, created['id'])
        with self.assertRaises(HttpError):
            self.service.redeem_reset(created['id'], first['reset_value'], 'alex-password-2')

    def make_agent_credential_for_new_user(self, admin, username):
        created = self.service.create_user(admin, username)
        made = self.service.create_agent(admin, name=username + ' agent', owner=created['id'],
                                         scopes=['read'])
        return created['id'], made['credential']['id']

    def test_reset_issue_freezes_admin_choice_on_token(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Test frozen reset choices')
        revoke_user, revoke_credential = self.make_agent_credential_for_new_user(admin, 'frozen-revoke')
        keep_user, keep_credential = self.make_agent_credential_for_new_user(admin, 'frozen-keep')
        field = 'revoke_agent_credentials_on_account_change'
        revoked = self.service.issue_reset(admin, revoke_user, **{field: True})
        kept = self.service.issue_reset(admin, keep_user, **{field: False})
        self.assertIs(True, revoked[field])
        self.assertIs(False, kept[field])
        for issued, expected in ((revoked, True), (kept, False)):
            record = self.service.state['reset_tokens'][token_hash(issued['reset_value'])]
            self.assertIs(expected, record[field])
        self.assertFalse(self.service.state['credentials'][revoke_credential]['revoked'])
        self.assertFalse(self.service.state['credentials'][keep_credential]['revoked'])
        self.service.redeem_reset(revoke_user, revoked['reset_value'], 'frozen-revoke-password')
        self.service.redeem_reset(keep_user, kept['reset_value'], 'frozen-keep-password')
        self.assertTrue(self.service.state['credentials'][revoke_credential]['revoked'])
        self.assertFalse(self.service.state['credentials'][keep_credential]['revoked'])

    def test_home_admin_may_revoke_but_office_keep_is_refused(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Test Home administrator choice')
        home_user, _ = self.make_agent_credential_for_new_user(admin, 'home-revoke')
        field = 'revoke_agent_credentials_on_account_change'
        issued = self.service.issue_reset(admin, home_user, **{field: True})
        self.assertIs(True, issued[field])
        record = self.service.state['reset_tokens'][token_hash(issued['reset_value'])]
        self.assertIs(True, record[field])
        office_user, _ = self.make_agent_credential_for_new_user(admin, 'office-keep')
        self.service.update_agent_credential_policy(admin, {'profile': 'office'}, 'Test Office required revocation')
        before = set(self.service.state['reset_tokens'])
        with self.assertRaises(HttpError) as caught:
            self.service.issue_reset(admin, office_user, **{field: False})
        self.assertEqual(422, caught.exception.status)
        self.assertEqual('The effective agent credential policy requires revocation on account change',
                         caught.exception.message)
        self.assertEqual(before, set(self.service.state['reset_tokens']))

    def test_legacy_or_malformed_token_choice_revokes(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Test legacy reset records')
        field = 'revoke_agent_credentials_on_account_change'
        missing = object()
        choices = (('missing', missing), ('none', None), ('string', 'false'),
                   ('zero', 0), ('one', 1), ('list', []), ('object', {}))
        for index, (label, malformed) in enumerate(choices):
            with self.subTest(choice=label):
                user_id, credential_id = self.make_agent_credential_for_new_user(
                    admin, 'legacy-reset-%d' % index)
                issued = self.service.issue_reset(admin, user_id, **{field: False})
                record = self.service.state['reset_tokens'][token_hash(issued['reset_value'])]
                if malformed is missing:
                    record.pop(field)
                else:
                    record[field] = malformed
                self.store.save()
                self.service.redeem_reset(user_id, issued['reset_value'], 'replacement-password-%d' % index)
                self.assertTrue(self.service.state['credentials'][credential_id]['revoked'])

    def test_unreadable_effective_policy_revokes_on_issue_change_redeem_and_disable(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Test unreadable policy')
        issue_user, issue_credential = self.make_agent_credential_for_new_user(admin, 'unreadable-issue')
        change_user, change_credential = self.make_agent_credential_for_new_user(admin, 'unreadable-change')
        redeem_user, redeem_credential = self.make_agent_credential_for_new_user(admin, 'unreadable-redeem')
        disable_user, disable_credential = self.make_agent_credential_for_new_user(admin, 'unreadable-disable')
        field = 'revoke_agent_credentials_on_account_change'
        pending = self.service.issue_reset(admin, redeem_user, **{field: False})
        self.service.state['agent_credential_policy'] = {'schema_version': 1, 'profile': 'home'}
        self.store.save()
        issued = self.service.issue_reset(admin, issue_user)
        record = self.service.state['reset_tokens'][token_hash(issued['reset_value'])]
        self.assertIs(True, record[field])
        self.assertFalse(self.service.state['credentials'][issue_credential]['revoked'])
        self.service.change_password(admin, change_user, None, 'unreadable-change-password')
        self.service.redeem_reset(redeem_user, pending['reset_value'], 'unreadable-redeem-password')
        self.service.disable_user(admin, disable_user)
        self.assertIs(True, issued[field])
        for credential_id in (change_credential, redeem_credential, disable_credential):
            self.assertTrue(self.service.state['credentials'][credential_id]['revoked'])

    def test_policy_change_between_issue_and_redeem_only_tightens(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        field = 'revoke_agent_credentials_on_account_change'
        self.service.update_agent_credential_policy(admin, {'profile': 'office'}, 'Issue a frozen revocation')
        revoke_user, revoke_credential = self.make_agent_credential_for_new_user(admin, 'policy-frozen-revoke')
        frozen_revoke = self.service.issue_reset(admin, revoke_user, **{field: True})
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Loosen after frozen revocation')
        self.service.redeem_reset(revoke_user, frozen_revoke['reset_value'], 'policy-frozen-revoke-password')
        self.assertTrue(self.service.state['credentials'][revoke_credential]['revoked'])
        keep_user, keep_credential = self.make_agent_credential_for_new_user(admin, 'policy-frozen-keep')
        frozen_keep = self.service.issue_reset(admin, keep_user, **{field: False})
        self.service.update_agent_credential_policy(admin, {'profile': 'office'}, 'Tighten after frozen keep')
        self.service.redeem_reset(keep_user, frozen_keep['reset_value'], 'policy-frozen-keep-password')
        self.assertTrue(self.service.state['credentials'][keep_credential]['revoked'])
        edited_user, edited_credential = self.make_agent_credential_for_new_user(admin, 'policy-edited-keep')
        edited = self.service.issue_reset(admin, edited_user, **{field: True})
        record = self.service.state['reset_tokens'][token_hash(edited['reset_value'])]
        record[field] = False
        self.store.save()
        self.service.redeem_reset(edited_user, edited['reset_value'], 'policy-edited-keep-password')
        self.assertTrue(self.service.state['credentials'][edited_credential]['revoked'])

    def test_password_change_uses_current_policy_and_always_revokes_sessions_and_workers(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Test password change policy')
        home, home_principal, home_token = self.make_user('home-password', 'home-password-1')
        office, office_principal, office_token = self.make_user('office-password', 'office-password-1')
        home_project = self.make_project(admin, 'Home password project')
        office_project = self.make_project(admin, 'Office password project')
        self.service.set_member(admin, home_project, home['id'], 'owner')
        self.service.set_member(admin, office_project, office['id'], 'owner')
        home_worker = self.service.issue_credential(home_principal, home_project)['id']
        office_worker = self.service.issue_credential(office_principal, office_project)['id']
        home_agent = self.service.create_agent(home_principal, name='Home password agent', scopes=['read'])
        office_agent = self.service.create_agent(office_principal, name='Office password agent', scopes=['read'])
        home_agent_id = home_agent['credential']['id']
        office_agent_id = office_agent['credential']['id']
        home_extra = self.service.login('home-password', 'home-password-1')['session_token']
        office_extra = self.service.login('office-password', 'office-password-1')['session_token']
        self.service.change_password(admin, home['id'], None, 'home-password-2')
        self.assertFalse(self.service.state['credentials'][home_agent_id]['revoked'])
        self.assertTrue(self.service.state['credentials'][home_worker]['revoked'])
        for token in (home_token, home_extra):
            self.assertTrue(self.service.state['sessions'][token_hash(token)]['revoked'])
        self.service.update_agent_credential_policy(admin, {'profile': 'office'}, 'Tighten password change policy')
        self.service.change_password(office_principal, office['id'],
                                     'office-password-1', 'office-password-2')
        for credential_id in (office_agent_id, office_worker):
            self.assertTrue(self.service.state['credentials'][credential_id]['revoked'])
        for token in (office_token, office_extra):
            self.assertTrue(self.service.state['sessions'][token_hash(token)]['revoked'])

    def test_disable_uses_current_policy_without_a_caller_override(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        field = 'revoke_agent_credentials_on_account_change'
        self.service.update_agent_credential_policy(admin, {'profile': 'home'}, 'Test Home account disable')
        home_user, home_credential = self.make_agent_credential_for_new_user(admin, 'home-disable')
        self.service.disable_user(admin, home_user)
        self.assertFalse(self.service.state['credentials'][home_credential]['revoked'])
        self.service.update_agent_credential_policy(admin, {'profile': 'office'}, 'Test Office account disable')
        office_user, office_credential = self.make_agent_credential_for_new_user(admin, 'office-disable')
        with self.assertRaises(TypeError):
            self.service.disable_user(admin, office_user, **{field: False})
        self.assertFalse(self.service.state['users'][office_user].get('disabled'))
        self.assertFalse(self.service.state['credentials'][office_credential]['revoked'])
        self.service.disable_user(admin, office_user)
        self.assertTrue(self.service.state['credentials'][office_credential]['revoked'])

    def test_superuser_cannot_be_disabled(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        with self.assertRaises(HttpError) as caught:
            self.service.disable_user(admin, admin.user_id)
        self.assertEqual(caught.exception.status, 409)

    # -- project isolation and roles ------------------------------------------
    def test_non_member_cannot_see_a_project(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        _, blair, _ = self.make_user('blair', 'blair-password-1')
        project = self.make_project(alex, 'Alpha')
        self.assertEqual('owner', self.service.require_project(alex, project)[1])
        with self.assertRaises(HttpError) as caught:
            self.service.require_project(blair, project)
        self.assertEqual(caught.exception.status, 404)

    def test_role_matrix_denies_viewer_mutations(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        created, blair, _ = self.make_user('blair', 'blair-password-1')
        project = self.make_project(alex, 'Alpha')
        self.service.set_member(alex, project, created['id'], 'viewer')
        self.assertEqual('viewer', self.service.require_project(blair, project)[1])
        with self.assertRaises(HttpError) as caught:
            self.service.require_project(blair, project, 'contributor')
        self.assertEqual(caught.exception.status, 403)
        # A viewer cannot promote itself, and only a superuser assigns owners.
        with self.assertRaises(HttpError):
            self.service.set_member(blair, project, blair.user_id, 'contributor')
        with self.assertRaises(HttpError):
            self.service.set_member(alex, project, created['id'], 'owner')
        self.service.set_member(admin, project, created['id'], 'contributor')
        self.assertEqual('contributor', self.service.require_project(blair, project)[1])

    def test_final_project_owner_cannot_be_removed_or_disabled(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        project = self.make_project(alex, 'Alpha')
        with self.assertRaises(HttpError) as caught:
            self.service.remove_member(alex, project, alex.user_id)
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(HttpError) as caught:
            self.service.disable_user(alex, alex.user_id)
        self.assertEqual(caught.exception.status, 409)

    def test_archived_project_still_authorizes_its_owner(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        project = self.make_project(alex, 'Alpha')
        self.service.archive_project(alex, project)
        with self.assertRaises(HttpError) as caught:
            self.service.archive_project(alex, project)
        self.assertEqual(caught.exception.status, 409)

    # -- actor binding ---------------------------------------------------------
    def test_session_actor_must_match_the_account(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        self.assertEqual(alex.user_id, self.service.bind_actor(alex, alex.user_id))
        with self.assertRaises(HttpError) as caught:
            self.service.bind_actor(alex, 'someone-else')
        self.assertEqual(caught.exception.status, 403)

    def test_credential_actor_namespace(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        project = self.make_project(admin, 'Alpha')
        secret = self.service.issue_credential(admin, project, actor='worker')['secret']
        worker = self.principal_for(secret)
        self.assertEqual('worker/run-9', self.service.bind_actor(worker, 'worker/run-9'))
        self.assertEqual('worker', self.service.bind_actor(worker, 'worker'))
        with self.assertRaises(HttpError):
            self.service.bind_actor(worker, 'other/run-9')

    # -- credentials -----------------------------------------------------------
    def test_credential_is_project_scoped_and_revocable(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        alpha = self.make_project(admin, 'Alpha')
        beta = self.make_project(admin, 'Beta')
        issued = self.service.issue_credential(admin, alpha, scopes=['tasks'])
        worker = self.principal_for(issued['secret'])
        self.assertEqual('credential', worker.via)
        self.assertEqual(alpha, self.service.require_project(worker, alpha)[0]['id'])
        with self.assertRaises(HttpError) as caught:
            self.service.require_project(worker, beta)
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(issued['secret'], required_scope='reviews')
        self.assertEqual(caught.exception.status, 403)
        self.service.revoke_credential(admin, alpha, issued['id'])
        with self.assertRaises(HttpError):
            self.principal_for(issued['secret'])

    def test_credential_expiry(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        project = self.make_project(admin, 'Alpha')
        secret = self.service.issue_credential(admin, project)['secret']
        self.clock.advance(self.service.credential_ttl + 1)
        with self.assertRaises(HttpError):
            self.principal_for(secret)

    def test_credential_issue_requires_ownership(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        _, blair, _ = self.make_user('blair', 'blair-password-1')
        project = self.make_project(admin, 'Alpha')
        self.service.set_member(admin, project, blair.user_id, 'contributor')
        with self.assertRaises(HttpError) as caught:
            self.service.issue_credential(blair, project)
        self.assertEqual(caught.exception.status, 403)

    def test_disabled_owner_credential_stops_working(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created = self.service.create_user(admin, 'alex')
        self.service.change_password(admin, created['id'], None, 'alex-password-1')
        alex = self.principal_for(self.service.login('alex', 'alex-password-1')['session_token'])
        # Admin remains an owner so alex is not the project's final owner.
        project = self.make_project(admin, 'Alpha')
        self.service.set_member(admin, project, created['id'], 'owner')
        secret = self.service.issue_credential(alex, project)['secret']
        self.service.disable_user(admin, created['id'])
        with self.assertRaises(HttpError):
            self.principal_for(secret)

    # -- idempotency -----------------------------------------------------------
    def test_idempotency_replay_and_payload_conflict(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        project = self.make_project(alex, 'Alpha')
        body = request_hash({'title': 'one'})
        self.assertIsNone(self.service.idempotency_check(alex, project, 'tasks.create', 'k1', body))
        digest = self.service.idempotency_begin(alex, project, 'tasks.create', 'k1', body)
        self.service.idempotency_commit(digest, 201, {'id': 'task_1'}, body_hash=body)
        self.assertEqual(('replay', 201, {'id': 'task_1'}),
                         self.service.idempotency_check(alex, project, 'tasks.create', 'k1', body))
        with self.assertRaises(HttpError) as caught:
            self.service.idempotency_check(alex, project, 'tasks.create', 'k1',
                                           request_hash({'title': 'two'}))
        self.assertEqual(caught.exception.status, 409)

    def test_idempotency_unknown_state_is_reported(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        project = self.make_project(alex, 'Alpha')
        digest = self.service.idempotency_begin(alex, project, 'tasks.create', 'k2',
                                                request_hash({'title': 'one'}))
        self.service.idempotency_unknown(digest)
        self.assertEqual(('unknown', None, None),
                         self.service.idempotency_check(alex, project, 'tasks.create', 'k2',
                                                        request_hash({'title': 'one'})))

    def test_idempotency_key_is_scoped_per_principal(self):
        _, alex, _ = self.make_user('alex', 'alex-password-1')
        _, blair, _ = self.make_user('blair', 'blair-password-1')
        project = self.make_project(alex, 'Alpha')
        body = request_hash({'title': 'one'})
        self.service.idempotency_begin(alex, project, 'tasks.create', 'shared', body)
        # The same key from a different principal does not collide.
        self.assertIsNone(self.service.idempotency_check(blair, project, 'tasks.create',
                                                         'shared', body))

    # -- redaction and canonical helpers --------------------------------------
    def test_audit_never_records_a_secret(self):
        admin = self.principal_for(self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        created, _, _ = self.make_user('alex', 'alex-password-1')
        project = self.make_project(admin, 'Alpha')
        issued = self.service.issue_credential(admin, project)
        reset = self.service.issue_reset(admin, created['id'])
        blob = json.dumps(self.service.state['audit'])
        for secret in (issued['secret'], reset['reset_value'], ADMIN_PASSWORD,
                       'alex-password-1'):
            self.assertNotIn(secret, blob)

    def test_state_never_persists_a_plaintext_token(self):
        _, _, token = self.make_user('alex', 'alex-password-1')
        state = json.dumps(self.service.export_state())
        self.assertNotIn(token, state)
        self.assertIn(token_hash(token)[:12], state)

    def test_canonical_json_and_request_hash_are_order_independent(self):
        self.assertEqual(canonical_json({'a': 1, 'b': 2}), canonical_json({'b': 2, 'a': 1}))
        self.assertEqual(request_hash({'a': 1, 'b': 2}), request_hash({'b': 2, 'a': 1}))
        self.assertNotEqual(request_hash({'a': 1}), request_hash({'a': 2}))

    def test_now_iso_shape(self):
        self.assertRegex(now_iso(0), r'^1970-01-01T00:00:00Z$')


class RegularStateReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp_path = unique_dir('regular-state-')
        self.addCleanup(shutil.rmtree, self.tmp_path, ignore_errors=True)

    def bounded(self, call):
        import threading
        result = []
        def run():
            try:
                result.append((True, call()))
            except BaseException as error:
                result.append((False, error))
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(3)
        self.assertFalse(worker.is_alive(), 'a state FIFO blocked the read')
        self.assertTrue(result)
        if result[0][0]:
            return result[0][1]
        raise result[0][1]

    def test_store_state_regular_missing_damaged_and_fifo(self):
        path = self.tmp_path / 'store.json'
        self.assertEqual(Store(path).state['schema_version'], 1)
        Store(path).save()
        self.assertEqual(Store(path).state['schema_version'], 1)
        real = self.tmp_path / 'store-real.json'
        path.rename(real)
        path.symlink_to(real.name)
        self.assertEqual(Store(path).state['schema_version'], 1)
        damaged = self.tmp_path / 'damaged.json'
        damaged.write_text('{not json', encoding='utf-8')
        with self.assertRaises(ValueError):
            Store(damaged)
        import os
        if not hasattr(os, 'mkfifo'):
            self.skipTest('FIFOs unavailable')
        fifo = self.tmp_path / 'fifo.json'
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            self.bounded(lambda: Store(fifo))

    def test_authority_and_legacy_journal_regular_missing_damaged_and_fifo(self):
        import http_authority
        state = self.tmp_path / 'authority.json'
        state.write_text(json.dumps({'schema_version': http_authority.SCHEMA_VERSION}),
                         encoding='utf-8')
        self.assertEqual(http_authority.read_state(state)['schema_version'],
                         http_authority.SCHEMA_VERSION)
        real = self.tmp_path / 'authority-real.json'
        state.rename(real)
        state.symlink_to(real.name)
        self.assertEqual(http_authority.read_state(state)['schema_version'],
                         http_authority.SCHEMA_VERSION)
        missing = self.tmp_path / 'missing.json'
        with self.assertRaises(http_authority.AuthorityDenied) as denied:
            http_authority.read_state(missing)
        self.assertEqual(denied.exception.message, 'Service authority state is unavailable')
        state.write_text('{not json', encoding='utf-8')
        with self.assertRaises(http_authority.AuthorityDenied) as denied:
            http_authority.read_state(state)
        self.assertEqual(denied.exception.message, 'Service authority state is unreadable')
        journal = self.tmp_path / 'journal.json'
        journal.write_text(json.dumps({'operation': {'state': 'committed'}}), encoding='utf-8')
        self.assertIn('operation', http_authority.read_legacy_journal(journal)['entries'])
        self.assertIsNone(http_authority.read_legacy_journal(missing))
        journal.write_text('{not json', encoding='utf-8')
        self.assertIsNone(http_authority.read_legacy_journal(journal))
        import os
        if not hasattr(os, 'mkfifo'):
            self.skipTest('FIFOs unavailable')
        fifo = self.tmp_path / 'fifo.json'
        os.mkfifo(fifo)
        with self.assertRaises(http_authority.AuthorityDenied) as denied:
            self.bounded(lambda: http_authority.read_state(fifo))
        self.assertEqual(denied.exception.message, 'Service authority state is unavailable')
        self.assertIsNone(self.bounded(lambda: http_authority.read_legacy_journal(fifo)))


if __name__ == '__main__':
    unittest.main()
