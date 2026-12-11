"""Interview links, slice 1 (kittrial-5bb.672): the link record.

A link's record lives in the web service's state document under its own key, ``state['interview_links']``,
keyed by the SHA-256 of its token, as an invite's lives under ``state['invites']``. An older kit keeps
the key and never reads it (docs/INTERVIEW_LINKS_DESIGN.md, section 0). These tests pin what every later
part leans on: the ids, the record's fields and its two clocks, what each state requires of them, the
label a guest is named by, what ``status`` answers, and that the state document carries the key across a
save and a load.
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
import http_auth
import interview_links as links
import interview_store
from http_auth import HttpError, Service, Store, hash_password, now_iso, token_hash

#: Two accounts as the service writes them (``Service.create_user``): Carol owns the project and
#: makes the links; Dave is a member whose display name has a space.
CAROL = 'usr_' + 'a' * 16
DAVE = 'usr_' + 'b' * 16
USERS = {
    CAROL: {'id': CAROL, 'username': 'cora', 'display_name': 'Cora Lee', 'password': None, 'superuser': False,
            'disabled': False, 'created_at': '2026-12-01T09:00:00Z'},
    DAVE: {'id': DAVE, 'username': 'dave', 'display_name': 'Dave', 'password': None, 'superuser': False,
           'disabled': True, 'created_at': '2026-12-01T09:00:00Z'},
}
INTERVIEW = 'iv-0123456789ab'
START = 1_800_000_000.0
#: What a bound record carries: the session fields, as ``bind`` will write them (design 1.3).
BOUND = {'bound_at': '2026-12-08T09:30:00Z', 'bound_session_hash': 'b' * 64, 'bound_csrf': 'c' * 43,
         'bound_from': {'address_group': '203.0.113.5', 'browser_family': 'Firefox'},
         'bound_issued_at': START + 3600, 'bound_issued_raw': START + 3600, 'bound_ttl': 7 * 86400}
NONCE = {'bind_nonce_hash': 'd' * 64, 'bind_nonce_until': START + 3600 + 120}
CONFIRMED = {'binding_confirmed_by': CAROL, 'binding_confirmed_at': '2026-12-08T09:31:00Z',
             'binding_confirmed_how': 'button'}


class Clock:
    def __init__(self, start=START):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class LinkRecordCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.clock = Clock()
        self.path = self.tmp / 'state.json'
        self.store = Store(self.path, clock=self.clock)
        self.service = Service(self.store)
        self.state = self.service.state
        self.state['users'].update({key: dict(value) for key, value in USERS.items()})
        self.state['usernames'].update({'cora': CAROL, 'dave': DAVE})

    def make(self, **fields):
        """A new record as ``create`` will ask for one, with the token it is keyed by."""
        asked = dict(project='alpha', inviter=CAROL, inviter_name='Cora Lee', label='Robin',
                     interview_id=INTERVIEW)
        asked.update(fields)
        return links.new_record(self.service, **asked)

    def bound(self, **changes):
        record, token = self.make()
        record.update(BOUND, state='bound')
        record.update(changes)
        return record, token


class NewRecordTest(LinkRecordCase):
    def test_a_new_record_its_token_and_what_it_never_holds(self):
        record, token = self.make()
        self.assertRegex(record['id'], links.LINK_ID)
        self.assertEqual(12, len(record['id']) - len('il-'))
        self.assertRegex(token, r'[A-Za-z0-9_-]{43}\Z')
        self.assertRegex(token_hash(token), r'[0-9a-f]{64}\Z')
        stored = json.dumps(record)
        self.assertNotIn(token, stored)
        self.assertNotIn(token_hash(token), stored)
        self.assertEqual(links.RECORD_FIELDS, set(record))
        self.assertEqual(39, len(record))
        self.assertIs(record, links.check_record(record))
        self.assertEqual({
            'schema_version': 1, 'id': record['id'], 'project': 'alpha', 'inviter': CAROL, 'label': 'Robin',
            'interview_id': INTERVIEW, 'created_at': now_iso(START), 'created_raw': START,
            'issued_at': START, 'issued_raw': START, 'ttl': 72 * 3600, 'expires_at': START + 72 * 3600,
            'check_code_hash': None, 'check_code_misses': 0, 'state': 'pending',
        }, {field: record[field] for field in ('schema_version', 'id', 'project', 'inviter', 'label', 'interview_id',
                                               'created_at', 'created_raw', 'issued_at', 'issued_raw', 'ttl',
                                               'expires_at', 'check_code_hash', 'check_code_misses', 'state')})
        self.assertEqual([None] * 24, [record[field] for field in sorted(links.RECORD_FIELDS) if field not in
                                       ('schema_version', 'id', 'project', 'inviter', 'label', 'interview_id',
                                        'created_at', 'created_raw', 'issued_at', 'issued_raw', 'ttl', 'expires_at',
                                        'check_code_hash', 'check_code_misses', 'state')])
        other, other_token = self.make()
        self.assertNotEqual(record['id'], other['id'])
        self.assertNotEqual(token, other_token)
        # Neither id is derived from the token: the same interview, two links, ids that share nothing.
        self.assertEqual(INTERVIEW, other['interview_id'])
        self.assertEqual(re.sub(r'[0-9a-f]', 'x', record['id']), 'il-xxxxxxxxxxxx')

    def test_what_the_inviter_asks_for_is_kept(self):
        code = hash_password('123456', minimum=6)
        record, _token = self.make(ttl=3600, check_code_hash=code, reissued_from='il-abcdef012345')
        self.assertEqual(code, record['check_code_hash'])
        self.assertEqual('il-abcdef012345', record['reissued_from'])
        self.assertEqual((3600, START, START + 3600), (record['ttl'], record['issued_at'], record['expires_at']))
        self.assertIs(record, links.check_record(record))
        record, _token = self.make(ttl=7 * 24 * 3600)
        self.assertEqual(7 * 24 * 3600, record['ttl'])

    def test_what_the_inviter_asks_for_is_refused(self):
        for bad in (dict(label='cora'), dict(label='CORA LEE'), dict(label='Dave'), dict(project='bad project'),
                    dict(project='-no'), dict(project=''), dict(inviter='Carol'), dict(inviter=''),
                    dict(interview_id='il-0123456789ab'), dict(interview_id='iv-XYZ'), dict(ttl=0),
                    dict(ttl=3600 - 1), dict(ttl=7 * 24 * 3600 + 1), dict(ttl=True), dict(ttl='3600'),
                    dict(ttl=3600.5), dict(check_code_hash=''), dict(check_code_hash='b' * 64),
                    dict(check_code_hash='scrypt$1$1$1$' + 'a' * 32 + '$' + 'b' * 64),
                    dict(check_code_hash='scrypt$16384$8$1$' + 'a' * 31 + '$' + 'b' * 64),
                    dict(reissued_from='iv-0123456789ab'), dict(reissued_from='il-0123456789g')):
            with self.subTest(bad=bad):
                with self.assertRaises(HttpError) as caught:
                    self.make(**bad)
                self.assertEqual(422, caught.exception.status, (bad, caught.exception.status))
        self.assertEqual({}, self.state.get('interview_links') or {})


class CheckRecordTest(LinkRecordCase):
    #: One wrong value for every field; each must be refused on its own.
    WRONG = {
        'schema_version': [2, True, '1', None],
        'id': ['', 'il-0123456789g', 'il-0123456789abc', INTERVIEW, 7, None],
        'project': ['', 'bad project', '-alpha', None, 3],
        'inviter': ['', 'sp ace\n', None, 12],
        'label': ['', 'x' * 61, 'Robin\n', None, 9],
        'interview_id': ['', 'iv-0123456789g', 'il-0123456789ab', None],
        'created_at': ['', 'yesterday', '2026-12-08T09:30:00', None, 5],
        'created_raw': [0, -1, float('inf'), float('nan'), True, '1800000000.0', None],
        'issued_at': [0, -1, float('inf'), True, None],
        'issued_raw': [0, float('nan'), False, None],
        'ttl': [0, -1, True, 3600.5, '3600', None],
        'expires_at': [0, float('inf'), True, None],
        'check_code_hash': ['', 'b' * 64, 'scrypt$0$8$1$' + 'a' * 32 + '$' + 'b' * 64, 5],
        'check_code_misses': [-1, True, 1.5, '0', None],
        'state': ['', 'open', 'BOUND', None, 1],
        'bound_at': ['', '2026-12-08T09:30:00', 5],
        'bound_session_hash': ['', 'b' * 63, 'b' * 65, 'B' * 64, 5],
        'bound_csrf': ['', 'c' * 19, 'c' * 201, 'has space in it and is long enough', 5],
        'bound_from': [{}, {'address_group': '203.0.113.5'}, '203.0.113.5',
                       {'address_group': '203.0.113.5', 'browser_family': 'Firefox', 'extra': 1},
                       {'address_group': '', 'browser_family': 'Firefox'},
                       {'address_group': '203.0.113.5', 'browser_family': ''},
                       {'address_group': 5, 'browser_family': 'Firefox'}],
        'bound_issued_at': [0, -1, float('inf'), True, '1800003600.0'],
        'bound_issued_raw': [0, float('nan'), True],
        'bound_ttl': [0, -1, True, 604800.5, '604800'],
        'bind_nonce_hash': ['', 'd' * 63, 'D' * 64, 5],
        'bind_nonce_until': [0, -1, float('inf'), True, None],
        'binding_confirmed_by': ['', ' Carol', 'line\nbreak', 5],
        'binding_confirmed_at': ['', '2026-12-08T09:31:00', 5],
        'binding_confirmed_how': ['', 'Button', 'code', 1],
        'interviewer_agent_id': ['', 'a b', 5],
        'interviewer_credential_id': ['', 'a b', 5],
        'consenting_owner': ['', 'a b', 5],
        'consented_at': ['', '2026-12-08T09:31:00', 5],
        'confirmed_summary_sequence': [0, -1, True, 2.5, '3'],
        'confirmed_drafts_digest': ['', 'e' * 63, 'e' * 65, 5],
        'items_complete_at': ['', '2026-12-08T09:31:00', 5],
        'recovery_fault_at': ['', '2026-12-08T09:31:00', 5],
        'reissued_from': ['', 'il-abcdef01234g', 'il-abcdef0123456', 5],
        'finished_at': ['', '2026-12-08T09:31:00', 5],
        'revoked_by': ['', '(somebody)', 're-check: ', 'carol', 'usr_a', 5],
        'revoked_at': ['', '2026-12-08T09:31:00', 5],
    }

    def full(self):
        """A record with every optional field set: finished, bound, confirmed, served by an interviewer."""
        record, token = self.bound(**NONCE)
        record.update(CONFIRMED, finished_at='2026-12-09T09:31:00Z', state='finished',
                      interviewer_agent_id='agent_' + 'c' * 16, interviewer_credential_id='cred_' + 'd' * 16,
                      consenting_owner=CAROL, consented_at='2026-12-08T09:00:00Z', confirmed_summary_sequence=12,
                      confirmed_drafts_digest='e' * 64, items_complete_at='2026-12-10T09:31:00Z',
                      recovery_fault_at='2026-12-10T10:31:00Z', reissued_from='il-abcdef012345')
        return record, token

    def test_every_field_is_checked_on_a_record_that_holds_everything(self):
        record, _token = self.full()
        self.assertIs(record, links.check_record(record))
        self.assertEqual(set(self.WRONG), links.RECORD_FIELDS)
        for field, wrongs in self.WRONG.items():
            for wrong in wrongs:
                damaged = dict(record, **{field: wrong})
                with self.subTest(field=field, wrong=wrong):
                    with self.assertRaises(ValueError) as caught:
                        links.check_record(damaged)
                    self.assertRegex(str(caught.exception), r'^Invalid interview link record')
        for field in links.RECORD_FIELDS:
            with self.subTest(missing=field):
                damaged = {key: value for key, value in record.items() if key != field}
                with self.assertRaises(ValueError):
                    links.check_record(damaged)
        with self.assertRaises(ValueError):
            links.check_record(dict(record, extra=1))
        for not_a_record in (None, [], 'x', 1, {}):
            with self.subTest(not_a_record=not_a_record):
                with self.assertRaises(ValueError):
                    links.check_record(not_a_record)

    def test_every_optional_field_may_be_empty_on_a_record_that_is_only_pending(self):
        record, _token = self.make()
        self.assertIs(record, links.check_record(record))
        for field in self.WRONG:
            if record[field] is not None:
                with self.subTest(required=field):
                    with self.assertRaises(ValueError):
                        links.check_record(dict(record, **{field: None}))

    def test_the_service_actors_a_revocation_may_name(self):
        for actor in (CAROL, links.RESTORE, links.CHECK_CODE, 're-check: project archived',
                      're-check: inviter right'):
            record, _token = self.make()
            record.update(state='revoked', revoked_by=actor, revoked_at='2026-12-08T09:31:00Z')
            with self.subTest(actor=actor):
                self.assertIs(record, links.check_record(record))

    def test_an_unbound_link_holds_no_session(self):
        for state in ('pending', 'expired'):
            record, _token = self.make()
            record['state'] = state
            self.assertIs(record, links.check_record(record))
            for field in BOUND:
                damaged = dict(record, **{field: BOUND[field]})
                with self.subTest(state=state, field=field):
                    with self.assertRaises(ValueError):
                        links.check_record(damaged)
            damaged = dict(record, **NONCE)
            with self.subTest(state=state, field='the nonce'):
                with self.assertRaises(ValueError):
                    links.check_record(damaged)

    def test_a_bound_link_holds_its_whole_session(self):
        record, _token = self.make()
        record['state'] = 'bound'
        with self.assertRaises(ValueError):
            links.check_record(record)
        for field in ('bound_at', 'bound_issued_at', 'bound_issued_raw', 'bound_ttl'):
            held = dict(record, **{name: value for name, value in BOUND.items() if name != field})
            with self.subTest(missing=field):
                with self.assertRaises(ValueError):
                    links.check_record(held)
        record.update(BOUND)
        self.assertIs(record, links.check_record(record))
        for state in ('bound', 'finished'):
            whole = dict(record, state=state, finished_at='2026-12-09T09:31:00Z' if state == 'finished' else None)
            self.assertIs(whole, links.check_record(whole))
        # The session may end while the link stays bound ("Forget this browser"): its hash goes, and the
        # CSRF value, worth nothing without it, goes with it. Where the guest bound from may be missing.
        forgotten = dict(record, bound_session_hash=None, bound_csrf=None)
        self.assertIs(forgotten, links.check_record(forgotten))
        without_from = dict(record, bound_from=None)
        self.assertIs(without_from, links.check_record(without_from))
        with self.assertRaises(ValueError):
            links.check_record(dict(record, bound_session_hash=None))
        # The bind nonce is kept with its deadline, and only with it.
        for field in NONCE:
            with self.subTest(nonce_without=field):
                with self.assertRaises(ValueError):
                    links.check_record(dict(record, **{field: NONCE[field]}))
        with_nonce = dict(record, **NONCE)
        self.assertIs(with_nonce, links.check_record(with_nonce))

    def test_revoked_and_finished_are_marked_by_their_own_fields(self):
        record, _token = self.make()
        with self.assertRaises(ValueError):
            links.check_record(dict(record, finished_at='2026-12-09T09:31:00Z'))
        with self.assertRaises(ValueError):
            links.check_record(dict(record, revoked_at='2026-12-09T09:31:00Z'))
        with self.assertRaises(ValueError):
            links.check_record(dict(record, state='revoked', revoked_at='2026-12-09T09:31:00Z'))
        with self.assertRaises(ValueError):
            links.check_record(dict(record, state='revoked', revoked_by=CAROL))
        with self.assertRaises(ValueError):
            links.check_record(dict(record, state='finished'))
        # A revoke keeps what was bound, as the restore step does, or clears the session, as forget does.
        for cleared in ({}, {'bound_session_hash': None, 'bound_csrf': None}):
            revoked = dict(record, state='revoked', revoked_by=links.RESTORE, revoked_at='2026-12-10T09:31:00Z')
            self.assertIs(revoked, links.check_record(revoked))
            revoked_bound, _token = self.bound(state='revoked', revoked_by=CAROL, revoked_at='2026-12-10T09:31:00Z',
                                               **cleared)
            self.assertIs(revoked_bound, links.check_record(revoked_bound))
        finished, _token = self.bound(state='finished', finished_at='2026-12-09T09:31:00Z')
        self.assertIs(finished, links.check_record(finished))
        with self.assertRaises(ValueError):
            links.check_record(dict(finished, finished_at=None))
        with self.assertRaises(ValueError):
            links.check_record(dict(finished, revoked_by=CAROL))

    def test_the_binding_confirmation_is_all_or_nothing(self):
        record, _token = self.bound()
        for field in CONFIRMED:
            with self.subTest(alone=field):
                with self.assertRaises(ValueError):
                    links.check_record(dict(record, **{field: CONFIRMED[field]}))
        for how in links.BINDING_HOW:
            confirmed = dict(record, **dict(CONFIRMED, binding_confirmed_how=how))
            self.assertIs(confirmed, links.check_record(confirmed))


class LabelTest(LinkRecordCase):
    def test_a_label_is_no_accounts_name(self):
        self.assertEqual('Robin', links.check_label('Robin', self.state))
        self.assertEqual('Robin', links.check_label('  Robin  ', self.state))
        for taken in ('cora', 'CORA', 'Cora Lee', 'cora lee', 'CORALEE', 'Cora-Lee', 'Cora_Lee',
                      ' c o r a ', 'DAVE', 'dave'):
            with self.subTest(label=taken):
                with self.assertRaises(HttpError) as caught:
                    links.check_label(taken, self.state)
                self.assertEqual((422, 'invalid_payload'), (caught.exception.status, caught.exception.code))
                self.assertEqual(links.LABEL_TAKEN, caught.exception.message)
        # Dave is disabled and still holds his name; a user record that is not a record is skipped.
        self.state['users'][DAVE]['disabled'] = False
        with self.assertRaises(HttpError):
            links.check_label('dave', self.state)
        self.state['users']['usr_broken'] = 'not a record'
        self.assertEqual('Dave Jr', links.check_label('Dave Jr', self.state))
        for fine in ('Carol', 'Caroline', 'Robinson', 'Cora-Lee Jr', 'Desk trader, rates', 'Robin (2)'):
            with self.subTest(label=fine):
                self.assertEqual(fine, links.check_label(fine, self.state))
        # Only accounts count: a project, an agent or a membership named so does not.
        self.state['agents'] = {'agent_' + 'c' * 16: {'name': 'Robin'}}
        self.assertEqual('Robin', links.check_label('Robin', self.state))
        self.assertEqual('Robin', links.check_label('Robin', {'users': None}))
        self.assertEqual('Robin', links.check_label('Robin', {}))

    def test_a_labels_form_is_the_stores_rule(self):
        for bad in (None, 7, '', '   ', '@Robin', 'Owner desk', 'super user', 'Invited by Carol', 'x' * 61,
                    'Robin\n', 'Robin\x7f', 'Rob‫in', 'guest'):
            with self.subTest(label=bad):
                with self.assertRaises(HttpError) as caught:
                    links.check_label(bad, self.state)
                self.assertEqual(422, caught.exception.status)
                self.assertIn(caught.exception.code, ('invalid', 'label_reserved'))
        self.assertEqual('Robin', links.check_label('Robin', self.state))
        self.assertEqual('coralee', links.fold_name(' Cora-Lee '))
        self.assertEqual('coralee', links.fold_name(' C,o-r a  LEE '))
        self.assertEqual('', links.fold_name(' - , '))


class StatusTest(LinkRecordCase):
    def test_pending_until_either_clock_says_otherwise(self):
        record, _token = self.make()
        self.assertEqual('pending', links.status(self.service, record))
        self.assertEqual('pending', links.status(self.service, record, record['expires_at'] - 1))
        self.assertEqual('expired', links.status(self.service, record, record['expires_at']))
        self.assertEqual('expired', links.status(self.service, record, record['expires_at'] + 1))
        # The raw clock on its own: a monotone moment still short of the deadline, a raw clock past the life.
        self.clock.advance(72 * 3600)
        self.assertEqual('expired', links.status(self.service, record, record['issued_at'] + 10))
        self.clock.advance(-72 * 3600)
        self.assertEqual('pending', links.status(self.service, record, record['issued_at'] + 10))
        self.clock.advance(72 * 3600 - 1)
        self.assertEqual('pending', links.status(self.service, record, record['issued_at'] + 10))

    def test_what_is_kept_is_answered_as_kept(self):
        record, _token = self.make()
        record['state'] = 'expired'
        self.assertEqual('expired', links.status(self.service, record, record['issued_at']))
        self.clock.advance(-1000)
        self.assertEqual('expired', links.status(self.service, record))
        for state, marks in (('revoked', {'revoked_by': links.RESTORE, 'revoked_at': '2026-12-08T09:31:00Z'}),
                             ('finished', {'finished_at': '2026-12-09T09:31:00Z'})):
            kept, _token = self.bound(state=state, **marks)
            links.check_record(kept)
            self.clock.advance(30 * 86400)
            with self.subTest(state=state):
                self.assertEqual(state, links.status(self.service, kept))
        # A bound link is not ended by the life it had before it bound: its session has its own clocks.
        bound, _token = self.bound()
        self.clock.advance(72 * 3600)
        self.assertEqual('bound', links.status(self.service, bound))


class StateDocumentTest(LinkRecordCase):
    def test_the_blank_state_holds_the_key_and_a_load_fills_it_in(self):
        self.assertEqual({}, http_auth._blank_state()['interview_links'])
        older = {key: value for key, value in http_auth._blank_state().items() if key != 'interview_links'}
        self.path.write_text(json.dumps(older), encoding='utf-8')
        loaded = Store(self.path, clock=self.clock).state
        self.assertEqual({}, loaded['interview_links'])
        self.assertNotIn('interview_links', older)

    def test_a_record_round_trips_under_its_tokens_hash(self):
        record, token = self.make()
        self.state['interview_links'] = {token_hash(token): record}
        self.store.save()
        again = Store(self.path, clock=self.clock).state
        self.assertEqual(1, again['schema_version'])
        self.assertEqual({token_hash(token): record}, again['interview_links'])
        self.assertIs(again['interview_links'][token_hash(token)],
                      links.check_record(again['interview_links'][token_hash(token)]))
        self.assertNotIn(token, self.path.read_text(encoding='utf-8'))
        self.assertEqual({}, Store(self.tmp / 'elsewhere.json', clock=self.clock).state['interview_links'])


class IdTest(unittest.TestCase):
    def test_the_ids_come_from_the_store_and_are_checked_apart(self):
        self.assertIs(links.LINK_ID, interview_store.LINK_ID)
        self.assertIs(links.INTERVIEW_ID, interview_store.INTERVIEW_ID)
        for _ in range(20):
            self.assertRegex(links.new_link_id(), r'il-[0-9a-f]{12}\Z')
        self.assertEqual(6, len(set(links.new_link_id() for _ in range(6))))


if __name__ == '__main__':
    unittest.main()
