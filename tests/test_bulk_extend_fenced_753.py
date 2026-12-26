"""kittrial-5bb.753 (agy R6-01, SECURITY): no extension reaches an interviewer's or a fenced key.

The stopped-service command ``agent-credentials-extend-all`` took every live agent key, so a flagged interviewer's
one-hour interview credential came back at +90 days. A key whose agent is a flagged interviewer, and a key with a
fenced scope (rooms, interview), is now refused 'ineligible'. Each condition stands alone, in the dry run and in the
apply, and neither holds back an ordinary key. The HTTP extension refuses a fenced key too, on any agent (part B).
"""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]

import http_auth  # noqa: E402
import http_authority  # noqa: E402
from http_auth import token_hash  # noqa: E402
import test_agent_credential_followups_294_r2 as followups  # noqa: E402
import test_http_state_restore_truth as truth  # noqa: E402

HOUR = 3600
INTERVIEW = http_authority.INTERVIEW_SCOPE
ROOMS = http_authority.ROOMS_SCOPE
#: The public answer for a fenced key, written out here: a changed sentence in the service has to fail these tests.
FENCED_MESSAGE = 'A credential with a fenced scope is never extended; it ends at its expiry.'


class BulkFencedCase(truth.BulkAgentCredentialExtensionTests):
    """The existing stopped-service fixture, without its own tests (dropped below)."""

    def setUp(self):
        super().setUp()
        # The saved policy extends to +90 days, as in agy's fixture.
        self.service.update_agent_credential_policy(self.owner, {'agent_credential_days': 90}, self.REASON)

    def interviewer(self, name):
        return self.service.create_agent(self.owner, name=name, interviews=True)['agent']['id']

    def plant(self, agent_id, scopes, *, life=None):
        """A live key written straight into the state: no route issues one to an interviewer yet."""
        secret = 'planted-753-%s-%s' % (agent_id, '-'.join(scopes))
        agent = self.service.state['agents'][agent_id]
        credential_id = 'cred_' + token_hash(secret)[:16]
        record = {'id': credential_id, 'user_id': agent['owner'], 'project_id': None, 'agent_id': agent_id,
                  'label': 'planted', 'scopes': list(scopes), 'actor': self.service.agent_actor(agent),
                  'token_hash': token_hash(secret), 'created_at': http_auth.now_iso(self.tick[0]), 'last_used': None,
                  'revoked': False}
        record.update(self.service._agent_expiry_metadata(self.service._expiry_now(), lifetime=life))
        self.service.state['credentials'][credential_id] = record
        self.service.state['credential_tokens'][token_hash(secret)] = credential_id
        self.store.save()
        return credential_id

    def disk_keys(self):
        """Every key record on disk, ordinary and fenced."""
        state = self.stored()
        return {**state['credentials'], **state.get('fenced_credentials', {})}

    def check(self, *, refused, extended):
        """Dry run and apply: ``refused`` are all 'ineligible' and unchanged on disk; exactly ``extended`` move."""
        self.assertTrue(self.service._credential_live(self.service.state['credentials'][refused[0]]))
        self.tick[0] += 60
        before = self.disk_keys()
        preview = self.result('--dry-run')
        self.assertEqual(sorted(extended), sorted(row['credential_id'] for row in preview['eligible']))
        self.assertEqual(dict.fromkeys(refused, 'ineligible'),
                         {row['credential_id']: row['reason'] for row in preview['refused']})
        self.assertEqual(before, self.disk_keys())
        code, out, error = self.command('--apply', preview['preview'])
        self.assertEqual(0, code, error)
        applied = truth.json.loads(out)
        self.assertIs(False, applied['replayed'])
        self.assertEqual(sorted(extended), sorted(row['credential_id'] for row in applied['extended']))
        after = self.disk_keys()
        for credential_id in refused:
            self.assertEqual(truth.json.dumps(before[credential_id]), truth.json.dumps(after[credential_id]))
        for credential_id in extended:
            self.assertEqual(self.tick[0] + 90 * self.DAY, after[credential_id]['expires_at'])
        return before, after


class BulkFencedTests(BulkFencedCase):
    def test_a_an_interviewers_ordinary_scope_key_is_ineligible(self):
        key = self.plant(self.interviewer('Asker'), ['read'])
        self.assertFalse(http_authority.is_fenced(self.service.state['credentials'][key]))      # the flag alone
        self.check(refused=[key], extended=[])

    def test_b_an_interviewers_one_hour_interview_key_keeps_its_expiry(self):
        key = self.plant(self.interviewer('Asker'), [INTERVIEW], life=HOUR)
        expiry = self.tick[0] + HOUR
        _before, after = self.check(refused=[key], extended=[])
        self.assertEqual(expiry, after[key]['expires_at'])

    def test_c_an_unflagged_agents_rooms_key_is_ineligible(self):
        answer = self.service.create_agent(self.owner, name='Room poster', scopes=[ROOMS])
        agent = self.service.state['agents'][answer['agent']['id']]
        self.assertFalse(http_authority.is_interviewer_agent(agent))                            # the scope alone
        self.store.save()
        self.check(refused=[answer['credential']['id']], extended=[])

    def test_c2_an_unflagged_agents_interview_key_is_ineligible(self):
        """The other fenced scope, with no flag to hide behind. Its agent's older ordinary key is still extended."""
        agent, ordinary = self.pair('Plain worker')
        self.assertFalse(http_authority.is_interviewer_agent(self.service.state['agents'][agent]))
        self.tick[0] += 1
        fenced = self.plant(agent, [INTERVIEW], life=HOUR)
        expiry = self.tick[0] + HOUR
        _before, after = self.check(refused=[fenced], extended=[ordinary])
        self.assertEqual(expiry, after[fenced]['expires_at'])

    def test_d_an_ordinary_key_is_still_extended(self):
        _agent, key = self.pair('Plain worker')
        self.store.save()
        self.tick[0] += 60
        preview = self.result('--dry-run')
        self.assertEqual(([key], []), ([row['credential_id'] for row in preview['eligible']], preview['refused']))
        applied = self.result('--apply', preview['preview'])
        self.assertEqual([key], [row['credential_id'] for row in applied['extended']])
        self.assertEqual(self.tick[0] + 90 * self.DAY, self.disk_keys()[key]['expires_at'])

    def test_e_a_newer_fenced_key_does_not_hold_back_the_ordinary_key_of_the_same_agent(self):
        for label, damaged in (('newer', False), ('newer, with no issuance stamp', True)):
            with self.subTest(fenced=label):
                self.store.refresh_authority(reload=True)
                for record in self.service.state['credentials'].values():
                    record['revoked'] = True
                agent, ordinary = self.pair('Mixed ' + str(damaged))
                self.tick[0] += 1
                fenced = self.plant(agent, [ROOMS])
                if damaged:
                    for stamp in ('agent_issued_raw', 'issued_raw'):
                        self.service.state['credentials'][fenced].pop(stamp, None)
                    self.store.save()
                self.tick[0] += 60
                before = self.disk_keys()
                preview = self.result('--dry-run')
                reasons = {row['credential_id']: row['reason'] for row in preview['refused']}
                self.assertEqual([ordinary], [row['credential_id'] for row in preview['eligible']])
                self.assertEqual('ineligible', reasons[fenced])
                applied = self.result('--apply', preview['preview'])
                self.assertEqual([ordinary], [row['credential_id'] for row in applied['extended']])
                after = self.disk_keys()
                self.assertEqual(before[fenced], after[fenced])
                self.assertEqual(self.tick[0] + 90 * self.DAY, after[ordinary]['expires_at'])

    def test_an_expired_fenced_or_interviewer_key_is_ineligible_not_expired(self):
        answer = self.service.create_agent(self.owner, name='Room poster', scopes=[ROOMS])
        flagged = self.plant(self.interviewer('Asker'), ['read'], life=HOUR)
        fenced = answer['credential']['id']
        self.service.state['credentials'][fenced]['expires_at'] = self.tick[0]
        self.store.save()
        self.tick[0] += 2 * HOUR
        preview = self.result('--dry-run')
        self.assertEqual({fenced: 'ineligible', flagged: 'ineligible'},
                         {row['credential_id']: row['reason'] for row in preview['refused']})

    def test_revoked_and_suspended_fenced_keys_keep_their_own_reasons(self):
        keys = {}
        for state in ('revoked', 'suspended'):
            answer = self.service.create_agent(self.owner, name='Room poster ' + state, scopes=[ROOMS])
            keys[answer['credential']['id']] = state
        for key, state in keys.items():
            self.service.state['credentials'][key][state] = \
                True if state == 'revoked' else {'at': '2026-12-08T00:00:00Z', 'reason': 'written by another kit'}
        self.store.save()
        preview = self.result('--dry-run')
        self.assertEqual(keys, {row['credential_id']: row['reason'] for row in preview['refused']})

    def test_the_preview_binds_the_refusal(self):
        """The eligible target is the same in both states; only what is refused as ineligible changed."""
        _agent, ordinary = self.pair('Plain worker')
        answer = self.service.create_agent(self.owner, name='Room poster', scopes=[ROOMS])
        fenced = answer['credential']['id']
        self.store.save()
        stale = self.result('--dry-run')
        self.service.state['credentials'][fenced]['revoked'] = True
        self.store.save()
        fresh = self.result('--dry-run')
        for preview in (stale, fresh):
            self.assertEqual([ordinary], [row['credential_id'] for row in preview['eligible']])
        self.assertNotEqual(stale['preview'], fresh['preview'])
        before = self.path.read_bytes()
        code, _out, error = self.command('--apply', stale['preview'])
        self.assertNotEqual(0, code)
        self.assertIn('The credential targets changed.', error)
        self.assertEqual(before, self.path.read_bytes())

    def test_the_preview_binds_which_key_is_refused(self):
        """Two older keys of one agent swap places: the eligible key and the number of refusals stay the same."""
        agent, first = self.pair('Plain worker')
        second, ordinary = self.another(agent), self.another(agent)
        previews = []
        for fenced, plain in ((first, second), (second, first)):
            self.service.state['credentials'][fenced]['scopes'] = [ROOMS]
            self.service.state['credentials'][plain]['scopes'] = ['read']
            self.store.save()
            preview = self.result('--dry-run')
            self.assertEqual([ordinary], [row['credential_id'] for row in preview['eligible']])
            self.assertEqual({fenced: 'ineligible', plain: 'superseded'},
                             {row['credential_id']: row['reason'] for row in preview['refused']})
            previews.append(preview['preview'])
        stale, fresh = previews
        self.assertNotEqual(stale, fresh)
        before = self.path.read_bytes()
        code, _out, error = self.command('--apply', stale)
        self.assertNotEqual(0, code)
        self.assertIn('The credential targets changed.', error)
        self.assertEqual(before, self.path.read_bytes())


class HttpFencedTests(followups.ExtensionRouteBase):
    def refused(self, answer, credential_id, before):
        self.assertEqual(409, answer.status, answer.data)
        self.assertEqual(FENCED_MESSAGE, answer.data['error']['message'])
        self.assertEqual(before, self.service.state['credentials'][credential_id])

    def test_a_fenced_key_is_refused_to_everyone_and_the_ordinary_key_still_extends(self):
        admin, _uid, token, pid, aid, _secret, ordinary = self.setup_target()
        rooms_agent, _secret, made = self.agent_secret(token, name='Room poster', projects=[pid], scopes=[ROOMS])
        self.assertFalse(http_authority.is_interviewer_agent(self.service.state['agents'][rooms_agent]))
        fenced = made['credential']['id']
        before = dict(self.service.state['credentials'][fenced])
        self.tick[0] += 60
        for label, caller, project in (('its owner', token, None), ('a superuser', admin, None),
                                       ('the project route', admin, pid)):
            with self.subTest(caller=label):
                self.refused(self.extend(caller, rooms_agent, fenced, project), fenced, before)
        allowed = self.extend(token, aid, ordinary)
        self.assertEqual(200, allowed.status, allowed.data)
        self.assertEqual(self.tick[0] + 30 * followups.DAY,
                         self.service.state['credentials'][ordinary]['expires_at'])

    def test_an_interview_key_of_an_unflagged_agent_is_refused_too(self):
        admin, _uid, token, pid, aid, _secret, ordinary = self.setup_target()
        agent, _secret, made = self.agent_secret(token, name='Plain worker', projects=[pid], scopes=[ROOMS])
        fenced = made['credential']['id']
        # No route issues the interview scope yet, so it is written into the state.
        self.service.state['credentials'][fenced]['scopes'] = [INTERVIEW]
        self.store.save()
        self.assertFalse(http_authority.is_interviewer_agent(self.service.state['agents'][agent]))
        before = dict(self.service.state['credentials'][fenced])
        self.tick[0] += 60
        for label, caller, project in (('its owner', token, None), ('a superuser', admin, None),
                                       ('the project route', admin, pid)):
            with self.subTest(caller=label):
                self.refused(self.extend(caller, agent, fenced, project), fenced, before)
        allowed = self.extend(token, aid, ordinary)
        self.assertEqual(200, allowed.status, allowed.data)

    def test_a_project_owner_who_is_no_superuser_is_refused_on_the_project_route(self):
        admin, _uid, token, pid, aid, _secret, ordinary = self.setup_target()
        rooms_agent, _secret, made = self.agent_secret(token, name='Room poster', projects=[pid], scopes=[ROOMS])
        fenced = made['credential']['id']
        other = self.create_account(admin, 'project-owner-753', 'synthetic-password-2')
        project_owner = self.login('project-owner-753', 'synthetic-password-2')[0]
        self.service.state['memberships'][pid][other] = 'owner'
        self.store.save()
        self.assertFalse(self.service.state['users'][other].get('superuser'))
        self.assertNotEqual(other, self.service.state['agents'][rooms_agent]['owner'])
        before = dict(self.service.state['credentials'][fenced])
        self.tick[0] += 60
        self.refused(self.extend(project_owner, rooms_agent, fenced, pid), fenced, before)
        # The route itself is open to this caller: an ordinary key of the same project extends.
        allowed = self.extend(project_owner, aid, ordinary, pid)
        self.assertEqual(200, allowed.status, allowed.data)


#: Round 3: ``scopes`` values that are not a list of known, ordinary scope names, and with which the store still loads.
MISSING = object()
UNUSABLE_SCOPES = (
    ('a bare string', 'rooms'),
    ('an object', {'scope': 'rooms'}),
    ('an object keyed by an ordinary scope', {'read': True}),
    ('an empty list', []),
    ('null', None),
    ('no field', MISSING),
    ('one unknown name', ['future']),
    ('an unknown name beside a known one', ['read', 'zz']),
)
#: Scopes that stand alone on their key but are not fenced.
STANDALONE_SCOPES = (http_authority.NUDGES_SCOPE, http_authority.VERIFY_SCOPE)


def set_scopes(record, scopes):
    if scopes is MISSING:
        record.pop('scopes', None)
    else:
        record['scopes'] = scopes


class OrdinaryScopesTests(unittest.TestCase):
    """The rule itself, on records the store would not load too."""

    def test_only_a_list_of_known_ordinary_names_passes(self):
        rule = getattr(http_authority, 'has_ordinary_scopes', None)
        self.assertIsNotNone(rule, 'http_authority.has_ordinary_scopes is missing')
        ordinary = sorted(set(http_authority.CREDENTIAL_SCOPES) - http_authority.FENCED_SCOPES)
        for scopes in [ordinary] + [[name] for name in ordinary]:
            with self.subTest(scopes=scopes):
                self.assertIs(True, rule({'scopes': scopes}))
        others = [value for _label, value in UNUSABLE_SCOPES] + [
            [ROOMS], [INTERVIEW], ['read', ROOMS], 123, True, [['rooms']], ['rooms', ['x']], ['read', None],
            ['read', {}], ('read',)]
        for scopes in others:
            record = {}
            set_scopes(record, scopes)
            with self.subTest(record=record):
                self.assertIs(False, rule(record))
        for record in (None, 'read', ['read'], ['scopes']):
            with self.subTest(record=record):
                self.assertIs(False, rule(record))


class BulkUnusableScopesTests(BulkFencedCase):
    """Round 3, the planner: a key is extended only when every one of its scopes is known and ordinary."""

    def damaged(self, agent_id, scopes):
        """A live key whose ``scopes`` in the state file is exactly ``scopes``."""
        self.tick[0] += 1
        key = self.plant(agent_id, ['read'])
        set_scopes(self.service.state['credentials'][key], scopes)
        self.store.save()
        self.assertEqual(scopes, self.stored()['credentials'][key].get('scopes', MISSING))
        return key

    def on_disk(self, credential_id):
        """The key's record exactly as the file spells it."""
        text = self.path.read_text(encoding='utf-8')
        name = truth.json.dumps(credential_id) + ':'
        self.assertEqual(1, text.count(name))
        start = text.index('{', text.index(name))
        return text[start:truth.json.JSONDecoder().raw_decode(text, start)[1]]

    def test_unusable_scopes_are_ineligible_and_hold_back_no_ordinary_key(self):
        _other, elsewhere = self.pair('Another worker')
        rows = []
        for label, scopes in UNUSABLE_SCOPES:
            agent, ordinary = self.pair('Worker with ' + label)
            rows.append((label, ordinary, self.damaged(agent, scopes)))
        self.tick[0] += 60
        ordinary_keys = sorted([elsewhere] + [ordinary for _label, ordinary, _bad in rows])
        before = {bad: self.on_disk(bad) for _label, _ordinary, bad in rows}
        whole = self.path.read_bytes()
        preview = self.result('--dry-run')
        self.assertEqual(whole, self.path.read_bytes())
        eligible = [row['credential_id'] for row in preview['eligible']]
        reasons = {row['credential_id']: row['reason'] for row in preview['refused']}
        for label, ordinary, bad in rows:
            with self.subTest(step='dry run', scopes=label):
                self.assertNotIn(bad, eligible)
                self.assertEqual('ineligible', reasons.get(bad))
                self.assertIn(ordinary, eligible)
        applied = self.result('--apply', preview['preview'])
        self.assertIs(False, applied['replayed'])
        extended = [row['credential_id'] for row in applied['extended']]
        after = self.disk_keys()
        for label, ordinary, bad in rows:
            with self.subTest(step='apply', scopes=label):
                self.assertNotIn(bad, extended)
                self.assertEqual(before[bad], self.on_disk(bad))
                self.assertEqual(self.tick[0] + 90 * self.DAY, after[ordinary]['expires_at'])
        self.assertEqual(ordinary_keys, sorted(extended))
        self.assertEqual(self.tick[0] + 90 * self.DAY, after[elsewhere]['expires_at'])

    def test_an_unusable_key_that_cannot_be_ordered_does_not_block_its_agent(self):
        agent, ordinary = self.pair('Plain worker')
        bad = self.damaged(agent, ['future'])
        for stamp in ('agent_issued_raw', 'issued_raw'):
            self.service.state['credentials'][bad].pop(stamp, None)
        self.store.save()
        self.check(refused=[bad], extended=[ordinary])

    def test_the_preview_binds_the_refusal_of_an_unusable_key(self):
        """The eligible target is the same in both states; only the refusal goes away."""
        _agent, ordinary = self.pair('Plain worker')
        other, second = self.pair('Damaged worker')
        self.service.state['credentials'][second]['revoked'] = True
        bad = self.damaged(other, ['read', 'zz'])
        stale = self.result('--dry-run')
        self.service.state['credentials'][bad]['revoked'] = True
        self.store.save()
        fresh = self.result('--dry-run')
        for preview in (stale, fresh):
            self.assertEqual([ordinary], [row['credential_id'] for row in preview['eligible']])
        self.assertNotEqual(stale['preview'], fresh['preview'])
        before = self.path.read_bytes()
        code, _out, error = self.command('--apply', stale['preview'])
        self.assertNotEqual(0, code)
        self.assertIn('The credential targets changed.', error)
        self.assertEqual(before, self.path.read_bytes())

    def test_scopes_that_stand_alone_but_are_not_fenced_extend_as_before(self):
        keys = [self.damaged(self.pair('Carrier of ' + scope)[0], [scope]) for scope in STANDALONE_SCOPES]
        self.tick[0] += 60
        preview = self.result('--dry-run')
        self.assertEqual(sorted(keys), sorted(row['credential_id'] for row in preview['eligible']))
        applied = self.result('--apply', preview['preview'])
        self.assertEqual(sorted(keys), sorted(row['credential_id'] for row in applied['extended']))
        for key in keys:
            self.assertEqual(self.tick[0] + 90 * self.DAY, self.disk_keys()[key]['expires_at'])


class HttpUnusableScopesTests(followups.ExtensionRouteBase):
    """Round 3, HTTP: the same shapes on the agent route and on the project route."""

    MESSAGE = 'A credential whose scopes are missing or not recognised is never extended; it ends at its expiry.'

    def on_disk(self, credential_id):
        return truth.json.loads(Path(self.store.path).read_text(encoding='utf-8'))['credentials'][credential_id]

    def damage(self, credential_id, scopes):
        set_scopes(self.service.state['credentials'][credential_id], scopes)
        self.store.save()
        return truth.json.dumps(self.on_disk(credential_id))

    def refused(self, answer, credential_id, before, message):
        self.assertEqual(409, answer.status, answer.data)
        self.assertEqual(message, answer.data['error']['message'])
        self.assertEqual(before, truth.json.dumps(self.service.state['credentials'][credential_id]))
        self.assertEqual(before, truth.json.dumps(self.on_disk(credential_id)))

    def test_unusable_scopes_are_refused_on_both_routes_and_an_ordinary_key_extends(self):
        admin, _uid, token, pid, aid, _secret, ordinary = self.setup_target()
        agent, _secret, made = self.agent_secret(token, name='Damaged worker', projects=[pid], scopes=['read'])
        bad = made['credential']['id']
        self.tick[0] += 60
        for label, scopes in UNUSABLE_SCOPES:
            before = self.damage(bad, scopes)
            for route, caller, project in (('agent', token, None), ('project', admin, pid)):
                with self.subTest(scopes=label, route=route):
                    self.refused(self.extend(caller, agent, bad, project), bad, before, self.MESSAGE)
        for route, caller, project in (('agent', token, None), ('project', admin, pid)):
            with self.subTest(scopes='ordinary', route=route):
                self.tick[0] += 60
                allowed = self.extend(caller, aid, ordinary, project)
                self.assertEqual(200, allowed.status, allowed.data)
                self.assertEqual(self.tick[0] + 30 * followups.DAY, self.on_disk(ordinary)['expires_at'])

    def test_a_fenced_key_keeps_the_message_of_its_own(self):
        admin, _uid, token, pid, _aid, _secret, _ordinary = self.setup_target()
        agent, _secret, made = self.agent_secret(token, name='Room poster', projects=[pid], scopes=[ROOMS])
        fenced = made['credential']['id']
        before = dict(self.service.state['credentials'][fenced])
        self.tick[0] += 60
        for caller, project in ((token, None), (admin, pid)):
            answer = self.extend(caller, agent, fenced, project)
            self.assertEqual(409, answer.status, answer.data)
            self.assertEqual(FENCED_MESSAGE, answer.data['error']['message'])
            self.assertEqual(before, self.service.state['credentials'][fenced])

    def test_the_message_names_no_scope(self):
        """Neither sentence does. The tests above hold the service to exactly these two texts."""
        for message in (self.MESSAGE, FENCED_MESSAGE):
            with self.subTest(message=message):
                words = set(message.lower().replace(';', ' ').replace('.', ' ').split())
                self.assertEqual(set(), words & (set(http_authority.CREDENTIAL_SCOPES) | http_authority.FENCED_SCOPES))

    def test_a_retry_with_the_same_idempotency_key_is_refused_again(self):
        _admin, _uid, token, _pid, aid, _secret, key = self.setup_target()
        self.tick[0] += 60
        before = self.damage(key, ['future'])
        for attempt in ('first', 'retry'):
            with self.subTest(attempt=attempt):
                self.refused(self.extend(token, aid, key, key='refused-753-r3'), key, before, self.MESSAGE)

    def test_a_completed_extension_is_not_replayed_once_the_scopes_are_unusable(self):
        _admin, _uid, token, _pid, aid, _secret, key = self.setup_target()
        self.tick[0] += 60
        first = self.extend(token, aid, key, key='completed-753-r3')
        self.assertEqual(200, first.status, first.data)
        before = self.damage(key, ['read', 'zz'])
        self.tick[0] += 60
        self.refused(self.extend(token, aid, key, key='completed-753-r3'), key, before, self.MESSAGE)

    def test_scopes_that_stand_alone_but_are_not_fenced_extend_as_before(self):
        _admin, _uid, token, _pid, aid, _secret, key = self.setup_target()
        for scope in STANDALONE_SCOPES:
            with self.subTest(scope=scope):
                self.damage(key, [scope])
                self.tick[0] += 60
                allowed = self.extend(token, aid, key)
                self.assertEqual(200, allowed.status, allowed.data)
                self.assertEqual(self.tick[0] + 30 * followups.DAY, self.on_disk(key)['expires_at'])


# The fixture class brings its own tests along; they run in their own module.
for name in unittest.defaultTestLoader.getTestCaseNames(truth.BulkAgentCredentialExtensionTests):
    setattr(BulkFencedCase, name, None)

if __name__ == '__main__':
    unittest.main()
