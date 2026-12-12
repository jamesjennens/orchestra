"""Interview links, the guest's side (kittrial-5bb.672, slice 1 step 3): view, bind, the guest routes.

Every HTTP test runs the real service on a real store behind the real HTTP server on 127.0.0.1,
behind a trusted proxy on loopback that forwards ``X-Forwarded-For`` and ``X-Forwarded-Proto``,
with a clock the test moves, the switch on and a configured public origin; the test is the page.

Covers:
  - G2: a view writes nothing, and what it shows (the label, the inviter and the intro only for a
    link that needs no check code; ``member_cookie`` when a member's session cookie rides along);
  - G3: a bind needs TLS and the configured public origin (an Origin header equal to it, or none
    with ``Sec-Fetch-Site: same-origin``); ``Origin: null``, a foreign origin, a query string and
    plain HTTP are refused before anything of the link is read, so no code is counted; with no
    public origin, 503;
  - G4: a link binds once; the same nonce retries once within two minutes (a fresh token and CSRF
    value, the first token refused); after the session's first read, after the second retry and
    after two minutes it is "already used", and the accepted session still answers;
  - what a bind keeps (its stamps, the address group and the browser family, the folder's
    confirmation for a link with a code, ONE audit line, no secret in the state file), the link's
    own cookie, a failed save taking it all back, and the project's open cap;
  - G5a: no non-anonymous route takes the guest token (Bearer, ``orchestra_session``, the guest
    cookie); G5b: a bind makes no account, session or credential; G5c: a guest route refuses a
    Bearer header and a doubled cookie, and answers as the guest beside a member's cookie;
  - G7: a revoke, the switch, an archived project, and the inviter's lost right or disable end
    the session (the next read says "closed"); ``interview_decision`` and its kept narrowing;
  - G13: five wrong codes end the link, one write each; G14: a re-issued link needs the new code
    and sees no earlier answers; G15: only answers, skips and real pauses refresh the idle limit;
  - G17: "Forget this browser"; G19/W1: what writes and what does not; G20: the per-link CSRF
    value, no value or transcript on a refusal, ``no-store`` and no CORS; G21: an interview by hand;
  - the settings: the session's life (one rule for the flags, the office keys and ``Service``),
    the public origin, and the two form functions of ``server_address``.
"""
import contextlib
import errno
import http.client
import http.cookies
import io
import json
import os
import secrets
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import http_service
import interview_links
import interview_store
import server_address
from http_auth import HttpError, Service, now_iso, token_hash
from test_interview_links_member import MemberInterviewCase, SaveFails
from test_lane_nudge_carrier import fill

ORIGIN = 'https://kit.example:8443'
FIREFOX = 'Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0'
NO_HEADER = object()
HOUR = 3600
DAY = 24 * HOUR
INTRO = 'We want your view on the morning hand-over.'
LABEL = 'Desk trader, rates'
GUEST_NAME = 'Desk trader, rates (guest, invited by Cora Lee)'
#: What ``GET me`` answers until the brief comes (slice 2): the progress line and the summary are None.
ME_KEYS = {'link', 'state', 'csrf', 'label', 'intro', 'paused', 'progress', 'open_question', 'messages',
           'summary'}
BIND_KEYS = {'link', 'state', 'csrf', 'intro', 'label', 'inviter'}
GUEST_ROUTES = {'interview_view', 'interview_bind', 'interview_me', 'interview_answer', 'interview_skip',
                'interview_pause', 'interview_forget'}
MEMBER = {'cora': {'name': 'Cora Lee', 'role': 'coordinator'}, 'olive': {'name': 'Olive Owner', 'role': 'owner'}}


def guest_header(link_id, token):
    """The Cookie header of a browser holding the link's own cookie."""
    return 'orchestra_guest_%s=%s' % (link_id, token)


class GuestCase(MemberInterviewCase):
    """The member harness with the switch on and a public origin the page's requests name."""

    def setUp(self):
        super().setUp()
        self.service.public_origin = ORIGIN

    def guest(self, method, path, body=None, *, origin=ORIGIN, secure=True, fetch_site=None, cookie=None,
              csrf=None, bearer=None, source='203.0.113.5', ua=FIREFOX, extra=None):
        """One request of the guest's page, as ``(status, body, sent headers)``. ``origin`` is the
        Origin header (``None`` sends ``null``; ``NO_HEADER`` sends none); ``cookie`` is a whole Cookie
        header value; ``extra`` are raw headers. ``secure`` sends ``X-Forwarded-Proto: https`` as the
        trusted proxy would."""
        headers = {}
        if source:
            headers['X-Forwarded-For'] = source
        if secure:
            headers['X-Forwarded-Proto'] = 'https'
        if origin is not NO_HEADER:
            headers['Origin'] = 'null' if origin is None else origin
        if fetch_site is not None:
            headers['Sec-Fetch-Site'] = fetch_site
        if cookie is not None:
            headers['Cookie'] = cookie
        if csrf is not None:
            headers['X-CSRF-Token'] = csrf
        if bearer is not None:
            headers['Authorization'] = 'Bearer ' + bearer
        if ua is not None:
            headers['User-Agent'] = ua
        data = None
        if body is not None:
            data = json.dumps(body)
            headers['Content-Type'] = 'application/json'
        headers.update(extra or {})
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=120)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            sent = {}
            for name, value in response.getheaders():
                sent.setdefault(name.lower(), []).append(value)
            return response.status, (json.loads(raw) if raw else None), sent
        finally:
            connection.close()

    def assertRefused(self, answer, status, code):
        """A refusal answers ``status``/``code`` with nothing but the error and the request id, no
        cookie, ``no-store`` and no CORS header (G20); answers its message."""
        got, body, headers = answer
        self.assertEqual(status, got, body)
        self.assertEqual(code, body['error']['code'], body)
        self.assertEqual({'error', 'request_id'}, set(body), body)
        self.assertNotIn('set-cookie', headers)
        self.assertEqual(['no-store'], headers.get('cache-control'))
        self.assertEqual([], [name for name in headers if name.startswith('access-control-')])
        return body['error']['message']

    def assertPrivate(self, answer):
        """A guest answer, success or error, is ``no-store`` and carries no CORS header."""
        headers = answer[2]
        self.assertEqual(['no-store'], headers.get('cache-control'))
        self.assertEqual([], [name for name in headers if name.startswith('access-control-')])

    def nonce(self):
        return secrets.token_urlsafe(16)

    def view(self, made, **how):
        return self.guest('POST', '/v1/interview/view', {'token': made['token']}, **how)

    def bind_body(self, made, **fields):
        body = {'token': made['token'], 'nonce': self.nonce()}
        if made.get('check_code') and 'code' not in fields:
            body['code'] = made['check_code']
        body.update(fields)
        return body

    def start(self, made, how=None, **fields):
        """Bind ``made`` as its page would; ``(the answer, the cookie's morsel, the sent headers)``."""
        status, answer, headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, **fields),
                                             **(how or {}))
        self.assertEqual(200, status, answer)
        return answer, self.guest_morsel(headers, answer['link']), headers

    def guest_morsel(self, headers, link_id):
        """The one cookie sent, parsed; it is the link's own."""
        sent = headers.get('set-cookie', [])
        self.assertEqual(1, len(sent), sent)
        jar = http.cookies.SimpleCookie()
        jar.load(sent[0])
        self.assertEqual(['orchestra_guest_' + link_id], list(jar))
        return jar['orchestra_guest_' + link_id]

    def me(self, made, token, **how):
        how.setdefault('cookie', guest_header(made['link']['id'], token))
        return self.guest('GET', '/v1/interview/%s/me' % made['link']['id'], None, **how)

    def write(self, made, token, action, body=None, csrf=None, **how):
        """POST one guest write with the link's cookie, and ``csrf`` as the page's value."""
        how.setdefault('cookie', guest_header(made['link']['id'], token))
        return self.guest('POST', '/v1/interview/%s/%s' % (made['link']['id'], action), body, csrf=csrf, **how)

    def record(self, made):
        with self.store.lock:
            return self.service.state['interview_links'][token_hash(made['token'])]

    def lines(self, made):
        return interview_store.load_lines(self.files_root / 'north', made['interview']['id'])

    def question(self, made, text, operation_id, who='cora'):
        """A member's question, asked by hand straight into the interview's folder."""
        return interview_store.post_question(self.files_root / 'north', made['interview']['id'], text,
                                             operation_id,
                                             dict(MEMBER[who], id=self.ids[who]))

    def denied(self):
        return [event for event in self.audit('authorization') if event['outcome'] == 'denied']

    @contextlib.contextmanager
    def counting(self):
        """Count the writes of the service state while the block runs."""
        real = self.store._write
        writes = []

        def counted():
            writes.append(1)
            return real()

        with mock.patch.object(self.store, '_write', side_effect=counted):
            yield writes

    def started(self, *flags):
        """The ``Service`` ``http_service.main`` built, by failing the start after it was built."""
        captured = {}

        def refuse(service, backend, **unused):
            captured['service'] = service
            raise OSError(errno.EIO, 'synthetic start failure')

        with mock.patch.object(http_service, 'create_server', side_effect=refuse), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError) as raised:
                http_service.main(['--state', str(self.tmp / 'started.json'), '--backend', 'inprocess',
                                   '--port', '0'] + list(flags))
        self.assertEqual(errno.EIO, raised.exception.errno)
        return captured['service']


class ViewTests(GuestCase):
    def test_g2_a_view_writes_nothing_and_shows_the_label_the_inviter_and_the_intro_without_a_code(self):
        made = self.create(check_code=False)
        ilid = made['link']['id']
        self.assertIsNone(made['check_code'])
        before = self.state_path.read_text(encoding='utf-8')
        with self.counting() as writes:
            status, shown, headers = self.view(made)
            self.clock.advance(3)
            self.assertEqual((200, shown), self.view(made)[:2])
        self.assertEqual(0, len(writes))
        self.assertEqual(before, self.state_path.read_text(encoding='utf-8'))
        self.assertEqual('pending', self.record(made)['state'])
        # the views alone bound nothing and were not told of
        self.assertEqual([], self.audit('interviews.bound'))
        # any number of views later, the link binds once (G2)
        self.assertEqual('bound', self.start(made)[0]['state'])
        self.assertEqual({'link': ilid, 'state': 'pending', 'check_code_needed': False, 'label': LABEL,
                          'inviter': 'Cora Lee', 'intro': INTRO}, shown)
        self.assertPrivate((status, shown, headers))
        self.assertIn('x-request-id', headers)
        self.assertEqual(1, len(self.audit('interviews.bound')))
        self.assertEqual([], self.denied())

    def test_g2_a_link_with_a_code_shows_that_it_needs_one_and_nothing_else(self):
        made = self.create(label='Credit desk')
        self.assertRegex(made['check_code'], r'^[0-9]{6}$')
        with self.counting() as writes:
            _status, shown, _ = self.view(made)
        self.assertEqual(0, len(writes))
        self.assertEqual({'link': made['link']['id'], 'state': 'pending', 'check_code_needed': True}, shown)
        self.assertEqual('Credit desk', made['interview']['label'])

    def test_the_view_names_a_member_cookie_and_nothing_else_of_the_browser(self):
        made = self.create(check_code=False)
        shown = {'link': made['link']['id'], 'state': 'pending', 'check_code_needed': False, 'label': LABEL,
                 'inviter': 'Cora Lee', 'intro': INTRO}
        status, body, _ = self.view(made, extra={'Cookie': 'orchestra_session=' + self.olive})
        self.assertEqual(200, status)
        self.assertIs(body.pop('member_cookie'), True)
        self.assertEqual(shown, body)
        for header in ('orchestra_session=', 'other=x', 'orchestra_session', 'orchestra_session-x=1'):
            with self.subTest(cookie=header):
                self.clock.advance(3)
                self.assertEqual(shown, self.view(made, extra={'Cookie': header})[1])

    def test_an_unknown_or_malformed_token_is_one_404_and_never_a_write(self):
        for token in (secrets.token_urlsafe(32), 'short', '', None, 5, 'x' * 44):
            with self.subTest(token=token):
                with self.counting() as writes:
                    message = self.assertRefused(self.guest('POST', '/v1/interview/view', {'token': token}),
                                                 404, 'link_not_found')
                self.assertEqual('This link is not one this site made, or it is not written right.', message)
                self.assertEqual(0, len(writes))
        self.assertEqual([], self.denied())

    def test_g_should6_malformed_and_unknown_tokens_are_never_echoed_in_view_or_bind_404_bodies(self):
        # Kills survivor M-G10-leak-token-in-error on both view and bind.
        probes = ('malformed-secret-token-probe-12345', 'bad!token@with#chars', secrets.token_urlsafe(32))
        for bad_token in probes:
            with self.subTest(token=bad_token):
                v_answer = self.guest('POST', '/v1/interview/view', {'token': bad_token})
                self.assertRefused(v_answer, 404, 'link_not_found')
                self.assertNotIn(bad_token, json.dumps(v_answer[1]))
                b_answer = self.guest('POST', '/v1/interview/bind',
                                      {'token': bad_token, 'nonce': self.nonce()})
                self.assertRefused(b_answer, 404, 'link_not_found')
                self.assertNotIn(bad_token, json.dumps(b_answer[1]))

    def test_the_view_refuses_a_query_string_an_unknown_field_and_plain_http(self):
        made = self.create(check_code=False)
        message = self.assertRefused(self.guest('POST', '/v1/interview/view?token=x', {'token': made['token']}),
                                     400, 'invalid_request')
        self.assertEqual('This request takes nothing in its query string.', message)
        self.assertRefused(self.guest('POST', '/v1/interview/view', {'token': made['token'], 'code': '123456'}),
                           422, 'invalid_payload')
        self.assertRefused(self.guest('POST', '/v1/interview/view', {'token': made['token']}, secure=False),
                           403, 'https_required')
        self.assertRefused(self.guest('POST', '/v1/interview/view', None), 422, 'invalid_payload')
        self.assertEqual(('pending', 0), (self.record(made)['state'], self.record(made)['check_code_misses']))

    def test_an_ended_link_is_a_410_saying_which_end_and_whom_to_ask(self):
        plain = self.create(check_code=False)
        coded = self.create(label='Credit desk')
        self.act('revoke', plain)
        message = self.assertRefused(self.view(plain), 410, 'link_ended')
        self.assertEqual('This link is revoked. Ask Cora Lee for a new one.', message)
        self.clock.advance(72 * HOUR + 1)
        message = self.assertRefused(self.view(coded), 410, 'link_ended')
        self.assertEqual('This link is expired. Ask the person who sent it to you for a new one.', message)
        # A pending link is expired on the raw clock alone, at a moment the monotone one still calls short
        # of its deadline; a revoked link is answered as it was kept, whatever moment is asked (as
        # invites.status keeps a revoked invite: step 1's test_what_is_kept_is_answered_as_kept).
        asked = self.service._expiry_now() - 72 * HOUR - 2
        self.assertEqual(('expired', 'expired', 'revoked'),
                         (interview_links.status(self.service, self.record(coded)),
                          interview_links.status(self.service, self.record(coded), asked),
                          interview_links.status(self.service, self.record(plain), asked)))
        # When the switch is off, every guest route including view is refused (design 1.1, g-m4-view-leaks).
        self.backend.interview_links_enabled = False
        self.assertRefused(self.view(plain), 403, 'interview_links_disabled')
        self.assertRefused(self.view(coded), 403, 'interview_links_disabled')

    def test_a_bound_link_views_as_bound_whatever_the_switch_and_a_pending_one_waits(self):
        made = self.create(check_code=False)
        self.start(made)
        self.assertEqual({'link': made['link']['id'], 'state': 'bound'}, self.view(made)[1])
        other = self.create(check_code=False)
        self.backend.interview_links_enabled = False
        with self.counting() as writes:
            message = self.assertRefused(self.view(other), 403, 'interview_links_disabled')
            self.clock.advance(3)
            self.assertRefused(self.view(made), 403, 'interview_links_disabled')
        self.assertEqual(interview_links.PAUSED, message)
        self.assertEqual('Interviews are switched off on this installation: this one waits until they are '
                         'on again.', message)
        self.assertEqual(0, len(writes))

    def test_m4_p4a_bound_link_view_is_refused_when_switch_is_off(self):
        made = self.create(check_code=False)
        self.start(made)
        self.backend.interview_links_enabled = False
        with self.counting() as writes:
            answer = self.view(made)
            self.assertRefused(answer, 403, 'interview_links_disabled')
        self.assertEqual(0, len(writes))
        raw = json.dumps(answer[1])
        for secret in (LABEL, 'Cora Lee', INTRO, made['link']['id']):
            self.assertNotIn(secret, raw)

    def test_m4_p4b_pending_view_refuses_and_hides_metadata_after_inviter_demotion_or_disable(self):
        made = self.create(check_code=False)
        self.demote('cora', 'viewer')
        with self.counting() as writes:
            answer = self.view(made)
            self.assertRefused(answer, 410, 'link_ended')
        self.assertEqual(0, len(writes))
        raw = json.dumps(answer[1])
        for text in (LABEL, 'Cora Lee', INTRO):
            self.assertNotIn(text, raw)
        # Re-promote then disable inviter: also refused without metadata.
        self.demote('cora', 'coordinator')
        self.assertEqual(200, self.call('POST', '/v1/accounts/%s/disable' % self.ids['cora'], {}, self.admin)[0])
        self.clock.advance(3)
        with self.counting() as writes:
            answer2 = self.view(made)
            self.assertRefused(answer2, 410, 'link_ended')
        self.assertEqual(0, len(writes))
        raw2 = json.dumps(answer2[1])
        for text in (LABEL, 'Cora Lee', INTRO):
            self.assertNotIn(text, raw2)

    def test_m4_p4c_pending_view_refuses_and_hides_metadata_when_project_archived_or_interview_closed(self):
        made = self.create(check_code=False)
        closed_one = self.create(check_code=False, label='Closed pending desk')
        interview_store.close(self.files_root / 'north', closed_one['interview']['id'])
        with self.counting() as writes:
            ans_closed = self.view(closed_one)
            self.assertRefused(ans_closed, 410, 'link_ended')
        self.assertEqual(0, len(writes))
        for text in ('Closed pending desk', 'Cora Lee', INTRO):
            self.assertNotIn(text, json.dumps(ans_closed[1]))

        self.assertEqual(200, self.call('POST', '/v1/projects/north/archive', {}, token=self.olive)[0])
        with self.counting() as writes:
            ans_arch = self.view(made)
            self.assertRefused(ans_arch, 410, 'link_ended')
        self.assertEqual(0, len(writes))
        for text in (LABEL, 'Cora Lee', INTRO):
            self.assertNotIn(text, json.dumps(ans_arch[1]))


class BindTransportTests(GuestCase):
    def test_g3_a_bind_needs_tls_the_public_origin_and_an_empty_query_string(self):
        made = self.create()
        body = self.bind_body(made)
        cases = (
            ('plain HTTP', dict(secure=False), 403, 'https_required'),
            ('a foreign origin', dict(origin='https://evil.example'), 403, 'origin_refused'),
            ('Origin: null', dict(origin=None), 403, 'origin_refused'),
            ('the host on another port', dict(origin='https://kit.example:8444'), 403, 'origin_refused'),
            ('no Origin and a cross-site fetch', dict(origin=NO_HEADER, fetch_site='cross-site'), 403,
             'origin_refused'),
            ('no Origin and a same-site fetch', dict(origin=NO_HEADER, fetch_site='same-site'), 403,
             'origin_refused'),
            ('no Origin and no Sec-Fetch-Site', dict(origin=NO_HEADER), 403, 'origin_refused'),
        )
        for name, how, status, code in cases:
            with self.subTest(case=name):
                with self.counting() as writes:
                    message = self.assertRefused(self.guest('POST', '/v1/interview/bind', body, **how), status, code)
                self.assertEqual(0, len(writes))
                self.assertEqual(0, self.record(made)['check_code_misses'])
                self.assertEqual('pending', self.record(made)['state'])
                if code == 'origin_refused':
                    self.assertEqual(interview_links.ORIGIN_REFUSED, message)
        self.assertEqual(interview_links.HTTPS_REQUIRED, self.assertRefused(
            self.guest('POST', '/v1/interview/bind', body, secure=False), 403, 'https_required'))
        for path in ('/v1/interview/bind?token=x', '/v1/interview/bind?'):
            self.assertRefused(self.guest('POST', path, body), 400, 'invalid_request')
        self.assertEqual([], self.audit('interviews.bound'))
        self.assertEqual([], self.denied())
        # the link is whole: it binds once the page asks properly
        self.assertEqual('bound', self.start(made)[0]['state'])

    def test_g3_without_a_public_origin_no_link_binds_and_the_view_still_answers(self):
        made = self.create(check_code=False)
        self.service.public_origin = None
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 503,
                                     'interview_links_unavailable')
        self.assertEqual(interview_links.NO_PUBLIC_ORIGIN, message)
        self.assertIn('--public-origin', message)
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made), origin=NO_HEADER,
                                      fetch_site='same-origin'), 503, 'interview_links_unavailable')
        self.assertEqual(200, self.view(made)[0])
        self.assertEqual('pending', self.record(made)['state'])

    def test_g3_the_origin_is_compared_in_one_form_and_a_same_origin_fetch_needs_no_origin_header(self):
        self.service.public_origin = 'https://kit.example'
        made = self.create(check_code=False)
        upper, morsel, _headers = self.start(made, how={'origin': 'HTTPS://Kit.Example:443'})
        self.assertEqual(BIND_KEYS, set(upper))
        self.assertEqual(('bound', LABEL, 'Cora Lee', INTRO),
                         (upper['state'], upper['label'], upper['inviter'], upper['intro']))
        self.assertRegex(upper['csrf'], r'^[A-Za-z0-9_-]{43}$')
        self.assertEqual(200, self.me(made, morsel.value)[0])
        fetched = self.create(check_code=False)
        _answer, morsel, _headers = self.start(fetched, how={'origin': NO_HEADER, 'fetch_site': 'same-origin'})
        self.assertEqual(200, self.me(fetched, morsel.value)[0])
        # an IPv6 public origin, as the form keeps it
        self.service.public_origin = 'https://[2001:DB8::1]:8443'
        self.assertEqual(200, self.guest('POST', '/v1/interview/bind', self.bind_body(self.create(check_code=False)),
                                         origin='https://[2001:db8:0:0::1]:8443')[0])

    def test_the_bind_body_takes_the_token_the_nonce_and_the_code_in_its_body_only(self):
        made = self.create()
        for body in ({'token': made['token']},
                     {'token': made['token'], 'nonce': 'short'},
                     {'token': made['token'], 'nonce': 'n' * 129},
                     {'token': made['token'], 'nonce': 'not url-safe!'},
                     dict(self.bind_body(made), code='12345'),
                     dict(self.bind_body(made), code='12345a'),
                     dict(self.bind_body(made), extra=1)):
            with self.subTest(body=body):
                self.assertRefused(self.guest('POST', '/v1/interview/bind', body), 422, 'invalid_payload')
        # a body without a token, or with one nobody issued, is the one answer an unknown token gets
        for token in (None, secrets.token_urlsafe(32), 'short', 5):
            with self.subTest(token=token):
                self.assertRefused(self.guest('POST', '/v1/interview/bind',
                                              {'token': token, 'nonce': self.nonce(), 'code': made['check_code']}),
                                   404, 'link_not_found')
        self.assertEqual(('pending', 0), (self.record(made)['state'], self.record(made)['check_code_misses']))
        # the token in a query string is not read at all
        self.assertRefused(self.guest('POST', '/v1/interview/bind?token=%s' % made['token'], {'nonce': self.nonce()}),
                           400, 'invalid_request')


class BindTests(GuestCase):
    def test_g4_a_link_binds_once_and_the_same_nonce_retries_once(self):
        made = self.create()
        ilid = made['link']['id']
        nonce = self.nonce()
        first, morsel1, _headers = self.start(made, nonce=nonce)
        self.assertEqual(BIND_KEYS, set(first))
        self.assertEqual(ilid, first['link'])
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 409,
                                     'link_used')
        self.assertEqual('This link has already been used. Ask the person who sent it to you for a new one.',
                         message)
        # the page's own retry within the two minutes: a fresh token and value, once
        status, again, headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce))
        self.assertEqual(200, status, again)
        morsel2 = self.guest_morsel(headers, ilid)
        self.assertEqual({key: first[key] for key in BIND_KEYS - {'csrf'}},
                         {key: again[key] for key in BIND_KEYS - {'csrf'}})
        self.assertNotEqual(first['csrf'], again['csrf'])
        self.assertNotEqual(morsel1.value, morsel2.value)
        record = self.record(made)
        self.assertEqual((token_hash(morsel2.value), again['csrf'], None, None),
                         (record['bound_session_hash'], record['bound_csrf'], record['bind_nonce_hash'],
                          record['bind_nonce_until']))
        self.assertRefused(self.me(made, morsel1.value), 403, 'guest_session_refused')
        status, body, _ = self.me(made, morsel2.value)
        self.assertEqual((200, again['csrf']), (status, body['csrf']))
        # the retry is spent: "already used" again, and the accepted session still answers
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce)), 409,
                           'link_used')
        self.clock.advance(3)
        self.assertEqual(200, self.me(made, morsel2.value)[0])
        self.assertEqual(1, len(self.audit('interviews.bound')))

    def test_g4_the_retry_is_used_up_by_the_sessions_first_read_by_a_second_retry_or_by_two_minutes(self):
        # a retry at 119 seconds still is the page's own
        fresh = self.create(check_code=False)
        nonce = self.nonce()
        self.start(fresh, nonce=nonce)
        self.clock.advance(119)
        status, again, headers = self.guest('POST', '/v1/interview/bind', self.bind_body(fresh, nonce=nonce))
        self.assertEqual(200, status, again)
        self.assertEqual(200, self.me(fresh, self.guest_morsel(headers, fresh['link']['id']).value)[0])
        # at two minutes it is not, and the session it replaced still answers
        timed = self.create(check_code=False)
        nonce = self.nonce()
        _answer, morsel, _headers = self.start(timed, nonce=nonce)
        self.clock.advance(120)
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(timed, nonce=nonce)), 409,
                           'link_used')
        self.assertEqual(200, self.me(timed, morsel.value)[0])
        # the session's first read uses it up
        read = self.create(check_code=False)
        nonce = self.nonce()
        _answer, morsel, _headers = self.start(read, nonce=nonce)
        self.assertEqual(200, self.me(read, morsel.value)[0])
        self.assertEqual((None, None), (self.record(read)['bind_nonce_hash'], self.record(read)['bind_nonce_until']))
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(read, nonce=nonce)), 409,
                           'link_used')
        self.clock.advance(3)
        self.assertEqual(200, self.me(read, morsel.value)[0])

    def test_a_bind_keeps_its_stamps_the_address_group_the_browser_family_and_the_folders_confirmation(self):
        made = self.create()
        nonce = self.nonce()
        t0 = self.clock()
        _answer, morsel, _headers = self.start(made, nonce=nonce)
        record = self.record(made)
        self.assertEqual(('bound', now_iso(t0), t0, t0, 7 * DAY),
                         (record['state'], record['bound_at'], record['bound_issued_at'],
                          record['bound_issued_raw'], record['bound_ttl']))
        self.assertEqual({'address_group': '203.0.113.5', 'browser_family': 'Firefox'}, record['bound_from'])
        self.assertEqual((token_hash(nonce), t0 + 120, token_hash(morsel.value)),
                         (record['bind_nonce_hash'], record['bind_nonce_until'], record['bound_session_hash']))
        interview_links.check_record(record)
        # a link with a code: the binding stands confirmed, on the record and in the folder
        self.assertEqual((self.ids['cora'], record['bound_at'], 'check code'),
                         (record['binding_confirmed_by'], record['binding_confirmed_at'],
                          record['binding_confirmed_how']))
        folder = self.folder_record(made)
        self.assertEqual((self.ids['cora'], record['bound_at'], 'check code'),
                         (folder['binding_confirmed_by'], folder['binding_confirmed_at'],
                          folder['binding_confirmed_how']))
        # a link without a code binds unconfirmed, as a button confirms it later
        plain = self.create(check_code=False)
        self.start(plain)
        record = self.record(plain)
        self.assertEqual((None, None, None), (record['binding_confirmed_by'], record['binding_confirmed_at'],
                                              record['binding_confirmed_how']))
        folder = self.folder_record(plain)
        self.assertEqual((None, None, None), (folder['binding_confirmed_by'], folder['binding_confirmed_at'],
                                              folder['binding_confirmed_how']))
        self.assertEqual('open', folder['state'])

    def test_the_cookie_is_the_links_own_httponly_strict_and_secure_and_nothing_else_is_sent(self):
        made = self.create(check_code=False)
        ilid = made['link']['id']
        _answer, morsel, headers = self.start(made)
        self.assertEqual(['orchestra_guest_%s=%s; Path=/v1/interview/%s/; HttpOnly; SameSite=Strict; Secure'
                          % (ilid, morsel.value, ilid)], headers['set-cookie'])
        self.assertRegex(morsel.value, r'^[A-Za-z0-9_-]{43}$')
        self.assertIs(morsel['httponly'], True)
        self.assertIs(morsel['secure'], True)
        self.assertEqual(('Strict', '/v1/interview/%s/' % ilid, ''), (morsel['samesite'], morsel['path'],
                                                                       morsel['max-age']))
        self.assertNotIn('orchestra_session', headers['set-cookie'][0])
        # two links fit in one browser: each cookie is named for its link
        other = self.create(check_code=False)
        _answer, morsel_b, headers_b = self.start(other)
        self.assertIn('orchestra_guest_%s=' % other['link']['id'], headers_b['set-cookie'][0])
        self.assertNotEqual(morsel.value, morsel_b.value)

    def test_a_bind_is_one_write_one_audit_line_and_no_secret_in_the_state_file(self):
        made = self.create()
        nonce = self.nonce()
        with self.counting() as writes:
            answer, morsel, _headers = self.start(made, nonce=nonce)
        self.assertEqual([1], writes)
        events = self.audit('interviews.bound')
        self.assertEqual(1, len(events))
        event = events[0]
        self.assertEqual(('committed', None, 'north',
                          'interview=%s link=%s from=203.0.113.5/Firefox' % (made['interview']['id'],
                                                                            made['link']['id'])),
                         (event['outcome'], event['user_id'], event['project_id'], event['reason']))
        self.assertIsInstance(event['request_id'], str)
        text = self.state_path.read_text(encoding='utf-8')
        for secret in (made['token'], morsel.value, nonce, made['check_code']):
            self.assertNotIn(secret, text, 'the state file holds a secret')
        self.assertIn(token_hash(made['token']), text)
        self.assertIn(token_hash(morsel.value), text)
        # The CSRF value is kept as itself, as a member session keeps its own (design 1.2,
        # guest-resume): a reloaded page must send it again, and it is no bearer secret without the cookie.
        self.assertEqual(answer['csrf'], self.record(made)['bound_csrf'])
        self.assertEqual([], self.denied())

    def test_g5b_a_bind_makes_no_account_session_credential_or_membership(self):
        keys = ('users', 'usernames', 'sessions', 'credentials', 'credential_tokens', 'agents', 'memberships')
        made = self.create(check_code=False)
        for key in keys:
            self.assertIn(key, self.service.state)
        before = {key: json.dumps(self.service.state[key], sort_keys=True) for key in keys}
        _answer, morsel, _headers = self.start(made)
        self.assertEqual(200, self.me(made, morsel.value)[0])
        self.assertEqual(200, self.write(made, morsel.value, 'pause', {'operation_id': 'op-p'},
                                         csrf=self.record(made)['bound_csrf'])[0])
        self.assertEqual(before, {key: json.dumps(self.service.state[key], sort_keys=True) for key in keys})

    def test_g5c_a_member_cookie_rides_along_and_is_never_read_as_the_guest(self):
        made = self.create(check_code=False)
        ilid = made['link']['id']
        shown = self.view(made, extra={'Cookie': 'orchestra_session=' + self.olive})[1]
        self.assertIs(shown.pop('member_cookie'), True)
        self.assertEqual('pending', shown['state'])
        # a bind beside a member's session cookie binds the guest only
        _answer, morsel, headers = self.start(made, how={'cookie': 'orchestra_session=' + self.olive})
        self.assertNotIn('orchestra_session', headers['set-cookie'][0])
        # the guest is answered as the guest, beside a live member cookie or a dead one
        for member in ('orchestra_session=' + self.olive, 'orchestra_session=not-a-live-session'):
            self.clock.advance(3)
            status, body, _ = self.me(made, morsel.value, cookie=member + '; ' + guest_header(ilid, morsel.value))
            self.assertEqual(200, status, body)
            self.assertEqual(ME_KEYS, set(body))
            self.clock.advance(3)
            self.assertEqual(self.me(made, morsel.value)[1], body)
        # the member routes read the member's own proof, never the guest cookie
        self.assertEqual(200, self.guest('GET', '/v1/projects/north/interviews',
                                         cookie=guest_header(ilid, morsel.value), bearer=self.olive)[0])
        self.assertRefused(self.guest('GET', '/v1/projects/north/interviews',
                                      cookie=guest_header(ilid, morsel.value)), 401, 'unauthenticated')

    def test_a_closed_interview_refuses_the_bind_and_leaves_the_link_pending(self):
        made = self.create(check_code=False)
        interview_store.close(self.files_root / 'north', made['interview']['id'])
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 410,
                                     'interview_closed')
        self.assertEqual('This interview is closed.', message)
        self.assertEqual(('pending', None), (self.record(made)['state'], self.record(made)['bound_session_hash']))

    def test_the_projects_open_cap_is_held_where_a_link_binds(self):
        self.assertEqual(30, interview_links.OPEN_MAX_PER_PROJECT)
        for _ in range(interview_links.OPEN_MAX_PER_PROJECT):
            self.assertEqual('bound', self.start(self.create(check_code=False))[0]['state'])
        extra = self.create(check_code=False)
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(extra)), 409,
                                     'too_many_open')
        self.assertEqual('Too many interviews are open in this project already (at most 30). Ask Cora Lee '
                         'to go on later.', message)
        self.assertEqual('pending', self.record(extra)['state'])
        # the cap is the project's own
        south = self.create(project='south', token=self.olive, check_code=False)
        self.assertEqual('bound', self.start(south)[0]['state'])

    def test_a_failed_save_takes_the_bind_back_and_sends_no_cookie(self):
        made = self.create()
        bound = lambda state: any(record['state'] == 'bound' for record in state['interview_links'].values())
        with SaveFails(self.store, when=bound):
            status, body, headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made))
        self.assertEqual((500, 'internal_error', {'error', 'request_id'}),
                         (status, body['error']['code'], set(body)))
        self.assertNotIn('set-cookie', headers)
        record = self.record(made)
        self.assertEqual(('pending', 0, None, None, None, None),
                         (record['state'], record['check_code_misses'], record['bound_session_hash'],
                          record['bound_csrf'], record['bind_nonce_hash'], record['binding_confirmed_at']))
        folder = self.folder_record(made)
        self.assertEqual((None, 'open'), (folder['binding_confirmed_by'], folder['state']))
        self.assertEqual([], self.audit('interviews.bound'))
        # N2: when bind's save raises, service.audit is never called (no phantom event before save).
        with SaveFails(self.store, when=bound), mock.patch.object(self.service, 'audit', wraps=self.service.audit) as spy:
            status_again, _body_again, _hdrs_again = self.guest('POST', '/v1/interview/bind', self.bind_body(made))
        self.assertEqual(500, status_again)
        self.assertFalse(any(call.args[2] == 'interviews.bound' for call in spy.call_args_list))
        # the link is whole: it binds once the disk takes the save
        _answer, morsel, _headers = self.start(made)
        self.assertEqual('bound', self.record(made)['state'])
        self.assertEqual(200, self.me(made, morsel.value)[0])

    def test_a_failed_save_of_the_retry_keeps_the_first_session(self):
        made = self.create(check_code=False)
        nonce = self.nonce()
        first, morsel, _headers = self.start(made, nonce=nonce)
        bound = lambda state: any(record['state'] == 'bound' for record in state['interview_links'].values())
        with SaveFails(self.store, when=bound):
            status, _body, headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce))
        self.assertEqual(500, status)
        self.assertNotIn('set-cookie', headers)
        record = self.record(made)
        self.assertEqual((token_hash(morsel.value), first['csrf'], token_hash(nonce)),
                         (record['bound_session_hash'], record['bound_csrf'], record['bind_nonce_hash']))
        # The first session is whole and the retry is still the page's to make (the session's first read
        # would spend it, G4): once the disk takes the save it is the one retry, a fresh token and CSRF
        # value with no second audit line, after which the first token is refused and the second answers.
        status, again, headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce))
        self.assertEqual(200, status, again)
        morsel2 = self.guest_morsel(headers, again['link'])
        self.assertNotEqual((morsel.value, first['csrf']), (morsel2.value, again['csrf']))
        self.assertEqual(1, len(self.audit('interviews.bound')))
        self.assertRefused(self.me(made, morsel.value), 403, 'guest_session_refused')
        status, body, _headers = self.me(made, morsel2.value)
        self.assertEqual((200, again['csrf']), (status, body['csrf']))


class CodeTests(GuestCase):
    def wrong(self, code, nth):
        return str((int(code) + nth) % 10 ** 6).zfill(6)

    def test_g13_four_wrong_codes_are_counted_one_write_each_and_the_fifth_ends_the_link(self):
        made = self.create()
        ilid = made['link']['id']
        for nth in range(1, 5):
            with self.subTest(nth=nth):
                with self.counting() as writes:
                    message = self.assertRefused(
                        self.guest('POST', '/v1/interview/bind',
                                   self.bind_body(made, code=self.wrong(made['check_code'], nth))),
                        403, 'check_code_refused')
                self.assertEqual('That is not the check code. %d tries left.' % (5 - nth), message)
                self.assertEqual([1], writes)
                self.assertEqual(('pending', nth), (self.record(made)['state'],
                                                    self.record(made)['check_code_misses']))
        with self.counting() as writes:
            message = self.assertRefused(
                self.guest('POST', '/v1/interview/bind', self.bind_body(made, code=self.wrong(made['check_code'], 5))),
                410, 'link_ended')
        self.assertEqual('This link was closed after 5 wrong check codes. Ask the person who sent it to you for '
                         'a new one.', message)
        self.assertEqual([1], writes)
        record = self.record(made)
        self.assertEqual(('revoked', 5, '(check code)'),
                         (record['state'], record['check_code_misses'], record['revoked_by']))
        self.assertIsNotNone(record['revoked_at'])
        events = self.audit('interviews.revoked')
        self.assertEqual(1, len(events))
        self.assertEqual(('committed', None, 'north', 'interview=%s link=%s (check code)' % (
            made['interview']['id'], ilid)),
            (events[0]['outcome'], events[0]['user_id'], events[0]['project_id'], events[0]['reason']))
        # the right code after the fifth is refused, and so is the link's read
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 410, 'link_ended')
        self.assertRefused(self.view(made), 410, 'link_ended')
        self.assertRefused(self.guest('GET', '/v1/interview/%s/me' % ilid), 403, 'guest_session_refused')
        self.assertEqual([], self.denied())
        # the link is dead and the inviter re-issues (decision .683, Q2): a new link with its own new code
        status, again = self.act('reissue', made, expect=201)
        self.assertEqual(('pending', True, ilid), (again['link']['state'], again['link']['check_code_needed'],
                                                  again['link']['reissued_from']))
        self.assertRegex(again['check_code'], r'\A[0-9]{6}\Z')
        self.assertNotEqual(made['check_code'], again['check_code'])
        self.assertEqual(('revoked', 5), (self.record(made)['state'], self.record(made)['check_code_misses']))

    def test_the_check_code_is_six_digits_and_one_of_another_shape_counts_nothing(self):
        """Decision .683, Q2: a 6-digit check code. What is made is six digits, and a bind takes six digits
        and nothing else: another shape is refused before the link is read, and counts no try."""
        made = self.create()
        self.assertRegex(made['check_code'], r'\A[0-9]{6}\Z')
        for code in ('1234567', '12 456', '１２３４５６', 123456, ['123456'], True):
            with self.subTest(code=code):
                with self.counting() as writes:
                    self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made, code=code)),
                                       422, 'invalid_payload')
                self.assertEqual([], writes)
        self.assertEqual(('pending', 0, None), (self.record(made)['state'], self.record(made)['check_code_misses'],
                                               self.record(made)['bind_nonce_hash']))

    def test_a_missing_code_counts_as_a_wrong_one(self):
        made = self.create()
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind',
                                                {'token': made['token'], 'nonce': self.nonce()}), 403,
                                     'check_code_refused')
        self.assertEqual('That is not the check code. 4 tries left.', message)
        self.assertEqual(1, self.record(made)['check_code_misses'])

    def test_the_right_code_still_binds_after_four_wrong_ones(self):
        made = self.create()
        for nth in range(1, 5):
            self.guest('POST', '/v1/interview/bind', self.bind_body(made, code=self.wrong(made['check_code'], nth)))
        _answer, morsel, _headers = self.start(made)
        self.assertEqual(200, self.me(made, morsel.value)[0])
        self.assertEqual((4, 'bound', 'check code'),
                         (self.record(made)['check_code_misses'], self.record(made)['state'],
                          self.folder_record(made)['binding_confirmed_how']))

    def test_a_code_for_a_link_that_needs_none_is_refused_and_counts_nothing(self):
        made = self.create(check_code=False)
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made, code='123456')),
                                     422, 'invalid_payload')
        self.assertEqual('This link needs no check code.', message)
        self.assertEqual(('pending', 0), (self.record(made)['state'], self.record(made)['check_code_misses']))


class GuestRouteTests(GuestCase):
    def setUp(self):
        super().setUp()
        self.made = self.create(check_code=False)
        self.ilid = self.made['link']['id']
        self.answer, self.morsel, _headers = self.start(self.made)
        self.token = self.morsel.value
        self.assertEqual(200, self.me(self.made, self.token)[0])

    def test_a_guest_route_refuses_a_bearer_header_a_doubled_cookie_and_a_missing_or_wrong_cookie(self):
        good = guest_header(self.ilid, self.token)
        cases = (('a Bearer header', dict(bearer=secrets.token_urlsafe(32)), 'authorization_refused'),
                 ('a Bearer header beside the cookie', dict(cookie=good, bearer='anything'),
                  'authorization_refused'),
                 ('no cookie', dict(cookie='other=x'), 'guest_session_refused'),
                 ('an empty cookie', dict(cookie='orchestra_guest_%s=' % self.ilid), 'guest_session_refused'),
                 ('a wrong token', dict(cookie=guest_header(self.ilid, 'x' * 43)), 'guest_session_refused'),
                 ('the cookie twice', dict(cookie='%s; %s' % (good, good)), 'guest_session_refused'),
                 ('another browser\'s cookie', dict(cookie=good.replace(self.token, secrets.token_urlsafe(32))),
                  'guest_session_refused'))
        with self.counting() as writes:
            for name, how, code in cases:
                with self.subTest(case=name):
                    message = self.assertRefused(self.me(self.made, self.token, **how), 403, code)
                    self.assertEqual({'authorization_refused': interview_links.BEARER_REFUSED,
                                      'guest_session_refused': interview_links.SESSION_REFUSED}[code], message)
                    for action, body in (('answer', {'text': 'x', 'operation_id': 'op-1'}),
                                         ('skip', {'operation_id': 'op-1'}), ('pause', {'operation_id': 'op-1'}),
                                         ('forget', {'operation_id': 'op-1'})):
                        self.assertRefused(self.write(self.made, self.token, action, body, **how), 403, code)
        self.assertEqual(0, len(writes))
        self.assertEqual([], self.denied())
        self.assertEqual([], self.lines(self.made))
        self.assertEqual(('bound', token_hash(self.token)),
                         (self.record(self.made)['state'], self.record(self.made)['bound_session_hash']))

    def test_an_unknown_or_malformed_link_id_is_404_and_a_query_string_is_refused(self):
        with self.counting() as writes:
            message = self.assertRefused(self.guest('GET', '/v1/interview/il-000000000000/me',
                                                     cookie=guest_header(self.ilid, self.token)), 404,
                                         'link_not_found')
            self.assertEqual(interview_links.LINK_UNKNOWN, message)
            for path in ('/v1/interview/%s/me?x=1' % self.ilid, '/v1/interview/%s/me?' % self.ilid,
                         '/v1/interview/%s/answer?' % self.ilid, '/v1/interview/%s/forget?x=1' % self.ilid):
                with self.subTest(path=path):
                    method = 'GET' if path.endswith(('me?x=1', 'me?')) else 'POST'
                    self.assertRefused(self.guest(method, path, {} if method == 'POST' else None,
                                                  cookie=guest_header(self.ilid, self.token)), 400,
                                       'invalid_request')
        self.assertEqual(0, len(writes))
        status, _body, _ = self.guest('GET', '/v1/interview/not-a-link-id/me', cookie=guest_header(self.ilid, self.token))
        self.assertEqual(404, status)

    def test_plain_http_is_refused_by_every_guest_route_and_the_view(self):
        csrf = self.answer['csrf']
        sends = (lambda: self.view(self.made, secure=False),
                 lambda: self.guest('POST', '/v1/interview/bind', self.bind_body(self.made), secure=False),
                 lambda: self.me(self.made, self.token, secure=False),
                 lambda: self.write(self.made, self.token, 'answer', {'text': 'x', 'operation_id': 'op-1'},
                                    csrf=csrf, secure=False),
                 lambda: self.write(self.made, self.token, 'skip', {'operation_id': 'op-1'}, csrf=csrf,
                                    secure=False),
                 lambda: self.write(self.made, self.token, 'pause', {'operation_id': 'op-1'}, csrf=csrf,
                                    secure=False),
                 lambda: self.write(self.made, self.token, 'forget', {'operation_id': 'op-1'}, csrf=csrf,
                                    secure=False))
        for send in sends:
            with self.subTest():
                message = self.assertRefused(send(), 403, 'https_required')
                self.assertEqual(interview_links.HTTPS_REQUIRED, message)
        self.assertEqual([], self.lines(self.made))
        self.assertEqual('bound', self.record(self.made)['state'])

    def raw_request(self, method, path, header_lines, body=None):
        """Send an HTTP/1.1 request over a raw socket so repeated header lines are preserved verbatim."""
        payload = json.dumps(body).encode('utf-8') if body is not None else b''
        lines = ['%s %s HTTP/1.1' % (method, path), 'Host: 127.0.0.1:%d' % self.port,
                 'X-Forwarded-For: 203.0.113.5', 'X-Forwarded-Proto: https', 'Connection: close']
        lines.extend(header_lines)
        if body is not None:
            lines.append('Content-Type: application/json')
            lines.append('Content-Length: %d' % len(payload))
        wire = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1') + payload
        with socket.create_connection(('127.0.0.1', self.port), timeout=30) as sock:
            sock.sendall(wire)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        head, _, raw_body = b''.join(chunks).partition(b'\r\n\r\n')
        status_line = head.split(b'\r\n', 1)[0].decode('latin-1')
        status = int(status_line.split(' ')[1])
        return status, (json.loads(raw_body.decode('utf-8')) if raw_body else None)

    def test_m3_p3a_split_cookie_lines_refused_with_no_write(self):
        good = guest_header(self.ilid, self.token)
        bogus = guest_header(self.ilid, 'bogus-' + 'x' * 30)
        self.clock.advance(3)
        with self.counting() as writes:
            status, body = self.raw_request('GET', '/v1/interview/%s/me' % self.ilid,
                                            ['Cookie: ' + good, 'Cookie: ' + bogus])
        self.assertEqual(403, status, body)
        self.assertEqual('guest_session_refused', body['error']['code'])
        self.assertNotIn('csrf', body)
        self.assertEqual(0, len(writes))
        # Member cookie in a second Cookie line is detected by view too.
        pending = self.create(check_code=False, label='Split session cookie')
        status, shown = self.raw_request('POST', '/v1/interview/view',
                                         ['Cookie: other=1', 'Cookie: orchestra_session=' + self.olive],
                                         {'token': pending['token']})
        self.assertEqual(200, status, shown)
        self.assertIs(shown.get('member_cookie'), True)

    def test_m3_p3b_duplicate_origin_fetch_site_csrf_and_authorization_refused_with_no_write(self):
        pending = self.create(check_code=False, label='Split origin')
        with self.counting() as writes:
            for header_lines in (
                ['Origin: ' + ORIGIN, 'Origin: https://evil.example'],
                ['Origin: https://evil.example', 'Origin: ' + ORIGIN],
                ['Sec-Fetch-Site: same-origin', 'Sec-Fetch-Site: cross-site'],
                ['Sec-Fetch-Site: cross-site', 'Sec-Fetch-Site: same-origin'],
            ):
                with self.subTest(bind_headers=header_lines):
                    status, body = self.raw_request('POST', '/v1/interview/bind',
                                                    header_lines, self.bind_body(pending))
                    self.assertEqual(403, status, body)
                    self.assertEqual('duplicate_header', body['error']['code'], body)
                    self.assertEqual('pending', self.record(pending)['state'])

            self.question(self.made, 'Any question?', 'op-q-m3')
            good = guest_header(self.ilid, self.token)
            for csrf_lines in (
                ['X-CSRF-Token: ' + self.answer['csrf'], 'X-CSRF-Token: bogus'],
                ['X-CSRF-Token: bogus', 'X-CSRF-Token: ' + self.answer['csrf']],
                ['X-CSRF-Token: ' + self.answer['csrf'], 'X-CSRF-Token: ' + self.answer['csrf']],
            ):
                with self.subTest(csrf_headers=csrf_lines):
                    status, body = self.raw_request('POST', '/v1/interview/%s/answer' % self.ilid,
                                                    ['Cookie: ' + good] + csrf_lines,
                                                    {'text': 'Answer.', 'operation_id': 'op-m3-ans'})
                    self.assertEqual(403, status, body)
                    self.assertEqual('duplicate_header', body['error']['code'], body)

            status, body = self.raw_request('GET', '/v1/interview/%s/me' % self.ilid,
                                            ['Cookie: ' + good,
                                             'Authorization: Bearer one',
                                             'Authorization: Bearer two'])
            self.assertEqual(403, status, body)
            self.assertEqual('duplicate_header', body['error']['code'], body)
        self.assertEqual(0, len(writes))
        self.assertEqual(['question'], [line['kind'] for line in self.lines(self.made)])

    def test_g5a_no_member_route_takes_the_guest_token(self):
        anonymous = {name for _verb, _pattern, name, open_, _csrf in http_service.ROUTES if open_}
        self.assertEqual(set(), GUEST_ROUTES - anonymous)
        swept = 0
        for verb, pattern, name, open_, _csrf in http_service.ROUTES:
            if open_:
                continue
            path = fill(pattern)
            self.assertIsNotNone(path, 'no sample path matches %s (%s)' % (pattern.pattern, name))
            for how, send in (('Bearer', dict(bearer=self.token)),
                              ('orchestra_session', dict(cookie='orchestra_session=' + self.token)),
                              ('the guest cookie', dict(cookie=guest_header(self.ilid, self.token)))):
                with self.subTest(route=name, how=how):
                    status, body, _ = self.guest(verb, path, {} if verb != 'GET' else None, **send)
                    self.assertEqual(401, status, '%s as %s answered %s: %r' % (name, how, status, body))
            swept += 1
        self.assertGreater(swept, 100)


class SessionEndTests(GuestCase):
    def opened(self, **fields):
        """A bound link whose session has read once (so its bind nonce is spent and nothing it does
        later writes for that reason)."""
        made = self.create(check_code=False, **fields)
        answer, morsel, _headers = self.start(made)
        self.assertEqual(200, self.me(made, morsel.value)[0])
        return made, answer, morsel

    def assertEnded(self, made, morsel, by):
        """The next read says "closed" and finds the cause stored on the link (G7, G20)."""
        message = self.assertRefused(self.me(made, morsel.value), 410, 'interview_closed')
        self.assertEqual('This interview is closed.', message)
        record = self.record(made)
        self.assertEqual(('revoked', by, None, None),
                         (record['state'], record['revoked_by'], record['bound_session_hash'],
                          record['bound_csrf']))
        self.assertIsNotNone(record['revoked_at'])
        # and the next read after it is the same answer, with nothing left to write
        self.assertRefused(self.me(made, morsel.value), 410, 'interview_closed')

    def test_g7_a_revoke_ends_the_session_and_the_next_read_says_closed(self):
        made, _answer, morsel = self.opened()
        self.act('revoke', made)
        self.assertEnded(made, morsel, self.ids['cora'])
        # a browser that holds the link id and no cookie of it is told nothing
        self.assertRefused(self.guest('GET', '/v1/interview/%s/me' % made['link']['id']), 403,
                           'guest_session_refused')
        message = self.assertRefused(self.view(made), 410, 'link_ended')
        self.assertEqual('This link is revoked. Ask Cora Lee for a new one.', message)
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 410, 'link_ended')
        self.assertRefused(self.write(made, morsel.value, 'answer', {'text': 'x', 'operation_id': 'op-1'},
                                      csrf='x' * 43), 410, 'interview_closed')

    def test_g7_the_switch_off_suspends_the_session_and_writes_nothing(self):
        made, answer, morsel = self.opened()
        pending = self.create(check_code=False)
        self.backend.interview_links_enabled = False
        with self.counting() as writes:
            for send in (lambda: self.me(made, morsel.value),
                         lambda: self.write(made, morsel.value, 'answer', {'text': 'x', 'operation_id': 'op-1'},
                                            csrf=answer['csrf']),
                         lambda: self.write(made, morsel.value, 'forget', {'operation_id': 'op-1'},
                                            csrf=answer['csrf']),
                         lambda: self.view(pending),
                         lambda: self.guest('POST', '/v1/interview/bind', self.bind_body(pending))):
                self.assertEqual(interview_links.PAUSED, self.assertRefused(send(), 403, 'interview_links_disabled'))
            # When the switch is off, viewing a bound link is refused too (design 1.1, g-m4-view-leaks).
            self.assertRefused(self.view(made), 403, 'interview_links_disabled')
        self.assertEqual(0, len(writes))
        record = self.record(made)
        self.assertEqual(('bound', token_hash(morsel.value), answer['csrf']),
                         (record['state'], record['bound_session_hash'], record['bound_csrf']))
        self.assertEqual('pending', self.record(pending)['state'])
        self.backend.interview_links_enabled = True
        self.clock.advance(3)
        self.assertEqual(200, self.me(made, morsel.value)[0])

    def test_g7_an_archived_project_ends_the_session_with_the_re_check_stored(self):
        made, _answer, morsel = self.opened()
        ilid = made['link']['id']
        pending = self.create(check_code=False)
        status, body = self.call('POST', '/v1/projects/north/archive', {}, token=self.olive)
        self.assertEqual(200, status, body)
        with self.counting() as writes:
            self.assertEnded(made, morsel, 're-check: project archived')
        self.assertEqual([1], writes)
        events = self.audit('interviews.revoked')
        self.assertEqual(1, len(events))
        self.assertEqual(('committed', None, 'north', 'interview=%s link=%s re-check: project archived' % (
            made['interview']['id'], ilid)),
            (events[0]['outcome'], events[0]['user_id'], events[0]['project_id'], events[0]['reason']))
        message = self.assertRefused(self.view(made), 410, 'link_ended')
        self.assertEqual('This link is revoked. Ask Cora Lee for a new one.', message)
        # a pending link of the archived project is revoked at its bind
        self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(pending)), 410, 'link_ended')
        self.assertEqual(('revoked', 're-check: project archived'),
                         (self.record(pending)['state'], self.record(pending)['revoked_by']))
        self.assertEqual(2, len(self.audit('interviews.revoked')))
        self.assertEqual('interview=%s link=%s re-check: project archived' % (
            pending['interview']['id'], pending['link']['id']), self.audit('interviews.revoked')[1]['reason'])

    def test_g7_the_inviter_losing_the_right_or_being_disabled_ends_the_session(self):
        made, _answer, morsel = self.opened()
        self.demote('cora')
        self.assertEnded(made, morsel, 're-check: inviter right')
        other, _answer, morsel_other = self.opened(token=self.cody)
        status, body = self.call('POST', '/v1/accounts/%s/disable' % self.ids['cody'], {}, token=self.admin)
        self.assertEqual(200, status, body)
        self.assertEnded(other, morsel_other, 're-check: inviter right')
        self.assertEqual(['interview=%s link=%s re-check: inviter right' % (link['interview']['id'],
                                                                           link['link']['id'])
                          for link in (made, other)],
                         [event['reason'] for event in self.audit('interviews.revoked')])

    def test_g7_a_link_whose_inviter_lost_the_right_is_revoked_at_its_bind(self):
        made = self.create(check_code=False)
        self.demote('cora')
        message = self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 410,
                                     'link_ended')
        self.assertEqual('This link is revoked. Ask Cora Lee for a new one.', message)
        record = self.record(made)
        self.assertEqual(('revoked', 're-check: inviter right'), (record['state'], record['revoked_by']))
        self.assertEqual(1, len(self.audit('interviews.revoked')))
        self.assertEqual([], self.audit('interviews.bound'))

    def test_g7_a_pending_link_past_its_life_is_ended_and_binds_no_more(self):
        made = self.create(check_code=False, ttl_hours=1)
        self.assertEqual('pending', self.record(made)['state'])
        self.clock.advance(HOUR)
        with self.counting() as writes:
            # what was done to the link is answered as it was kept: nothing is written for a life that passed
            self.assertEqual('expired', interview_links.status(self.service, self.record(made)))
            message = self.assertRefused(self.view(made), 410, 'link_ended')
            self.assertEqual('This link is expired. Ask Cora Lee for a new one.', message)
            self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 410, 'link_ended')
            self.assertRefused(self.guest('GET', '/v1/interview/%s/me' % made['link']['id']), 403,
                               'guest_session_refused')
        self.assertEqual(0, len(writes))
        self.assertEqual(('pending', None), (self.record(made)['state'], self.record(made)['bound_session_hash']))
        self.assertEqual([], self.audit('interviews.bound'))
        # the interview itself stays open: a new link can be made for it (by a session of this hour)
        self.cora = self.session('cora', 'cora-password-1')
        status, again = self.act('reissue', made, expect=201)
        self.assertEqual((201, 'pending', made['interview']['id']),
                         (status, again['link']['state'], again['interview']['id']))

    def test_interview_decision_answers_open_suspended_or_revoked_by_the_unusable_rule(self):
        made, _answer, _morsel = self.opened()
        verdict = ('conflict', 'closed for good')
        with self.store.lock:
            record = self.record(made)
            self.assertEqual('open', interview_links.interview_decision(self.service, 'north', record, enabled=True))
            self.assertEqual('open', interview_links.interview_decision(
                self.service, 'north', record, enabled=True, unusable=lambda project_id: None))
            with self.counting() as writes:
                self.assertEqual('suspended', interview_links.interview_decision(
                    self.service, 'north', record, enabled=False, unusable=lambda project_id: verdict))
            self.assertEqual(0, len(writes))
            self.assertEqual('revoked', interview_links.interview_decision(
                self.service, 'north', record, enabled=True, unusable=lambda project_id: verdict,
                request_id='req-unusable'))
        record = self.record(made)
        self.assertEqual(('revoked', 're-check: project unusable'), (record['state'], record['revoked_by']))
        events = self.audit('interviews.revoked')
        self.assertEqual([('committed', 'req-unusable', 'interview=%s link=%s re-check: project unusable' % (
            made['interview']['id'], made['link']['id']))],
            [(event['outcome'], event['request_id'], event['reason']) for event in events])

    def test_a_failed_save_of_the_revocation_keeps_it_in_memory_as_committed_unsaved(self):
        made, _answer, morsel = self.opened()
        ilid = made['link']['id']
        revoked = lambda state: any(record['state'] == 'revoked' for record in state['interview_links'].values())
        status, body = self.call('POST', '/v1/projects/north/archive', {}, token=self.olive)
        self.assertEqual(200, status, body)
        with SaveFails(self.store, when=revoked):
            message = self.assertRefused(self.me(made, morsel.value), 410, 'interview_closed')
        self.assertEqual('This interview is closed.', message)
        self.assertEqual(('revoked', 're-check: project archived'),
                         (self.record(made)['state'], self.record(made)['revoked_by']))
        events = self.audit('interviews.revoked')
        self.assertEqual([('committed-unsaved', 'interview=%s link=%s re-check: project archived' % (
            made['interview']['id'], ilid))], [(event['outcome'], event['reason']) for event in events])
        self.assertEqual('bound', [record for record in self.on_disk()['interview_links'].values()
                                   if record['id'] == ilid][0]['state'])
        self.assertIsNotNone(self.store.unsaved_since)
        # the next save writes both
        self.store.save()
        self.assertEqual('revoked', [record for record in self.on_disk()['interview_links'].values()
                                     if record['id'] == ilid][0]['state'])
        self.assertRefused(self.me(made, morsel.value), 410, 'interview_closed')


class ReissueTests(GuestCase):
    def test_g_should4_reissue_resets_and_updates_interview_binding_confirmation(self):
        first = self.create(check_code=False, label='Reissue confirm desk')
        self.start(first)
        self.act('confirm-binding', first, token=self.cora)
        self.assertEqual((self.ids['cora'], 'button'),
                         (self.folder_record(first)['binding_confirmed_by'],
                          self.folder_record(first)['binding_confirmed_how']))
        # Olive re-issues the interview: interview.json clears the earlier link's confirmation.
        status, reissued = self.act('reissue', first, token=self.olive, expect=201)
        self.assertIsNone(self.folder_record(first)['binding_confirmed_at'])
        self.assertIsNone(self.folder_record(first)['binding_confirmed_by'])
        self.assertIsNone(self.folder_record(first)['binding_confirmed_how'])
        # Guest binds the re-issued link with its check code: interview.json holds Olive's check-code confirmation.
        self.start(reissued)
        updated = self.folder_record(first)
        self.assertEqual((self.ids['olive'], 'check code'),
                         (updated['binding_confirmed_by'], updated['binding_confirmed_how']))
        self.assertIsNotNone(updated['binding_confirmed_at'])
        # Link 1 keeps its historical button confirmation by Cora on its link record.
        self.assertEqual((self.ids['cora'], 'button'),
                         (self.record(first)['binding_confirmed_by'], self.record(first)['binding_confirmed_how']))

    def test_g14_a_re_issued_link_needs_the_new_code_and_sees_no_earlier_answers(self):
        one = self.create()
        ilid1, ivid = one['link']['id'], one['interview']['id']
        _answer, morsel1, _headers = self.start(one)
        first = self.question(one, 'What did the desk get wrong?', 'op-q1')
        status, written, _headers = self.write(one, morsel1.value, 'answer',
                                               {'text': 'The rates.', 'operation_id': 'op-a1'},
                                               csrf=self.record(one)['bound_csrf'])
        self.assertEqual(200, status, written)
        second = self.question(one, 'And the hand-over?', 'op-q2')
        # a re-issued link ALWAYS needs a code (decision .683, Q2): the request cannot turn it off
        self.act('reissue', one, expect=422, check_code=False)
        status, two = self.act('reissue', one, expect=201)
        ilid2 = two['link']['id']
        self.assertNotEqual(ilid1, ilid2)
        self.assertRegex(two['check_code'], r'^[0-9]{6}$')
        self.assertNotEqual(one['check_code'], two['check_code'])
        # the first link is ended: its session hears "closed"
        self.assertRefused(self.me(one, morsel1.value), 410, 'interview_closed')
        self.assertRefused(self.view(one), 410, 'link_ended')
        self.assertEqual({'link': ilid2, 'state': 'pending', 'check_code_needed': True}, self.view(two)[1])
        # the new link needs its own code: neither none nor the first link's opens it
        for code, left in ((None, 4), (one['check_code'], 3)):
            with self.subTest(code=code):
                message = self.assertRefused(
                    self.guest('POST', '/v1/interview/bind', self.bind_body(two, code=code)), 403, 'check_code_refused')
                self.assertEqual('That is not the check code. %d tries left.' % left, message)
        self.assertEqual(('pending', 2), (self.record(two)['state'], self.record(two)['check_code_misses']))
        answer, morsel2, _headers = self.start(two)
        self.assertEqual('check code', self.record(two)['binding_confirmed_how'])
        status, body, _ = self.me(two, morsel2.value)
        self.assertEqual(200, status)
        self.assertEqual(('And the hand-over?', ['And the hand-over?']),
                         (body['open_question']['text'], [line['text'] for line in body['messages']]))
        self.assertEqual([second['sequence']], [line['sequence'] for line in body['messages']])
        self.assertEqual((LABEL, INTRO, False, answer['csrf']), (body['label'], body['intro'], body['paused'],
                                                                 body['csrf']))
        # the folder still holds the whole interview
        self.assertEqual(['question', 'answer', 'question'], [line['kind'] for line in self.lines(one)])
        self.assertEqual(first['sequence'] + 2, self.lines(one)[-1]['sequence'])
        self.assertEqual(ivid, two['interview']['id'])


class IdleTests(GuestCase):
    def opened(self):
        made = self.create(check_code=False)
        answer, morsel, _headers = self.start(made)
        return made, answer, morsel

    def answer(self, made, morsel, answer, text='The rates.', operation_id='op-a'):
        self.question(made, 'Question %s?' % operation_id, 'op-q-' + operation_id)
        status, written, _headers = self.write(made, morsel.value, 'answer', {'text': text, 'operation_id': operation_id},
                                               csrf=answer['csrf'])
        self.assertEqual(200, status, written)
        return written

    def test_n1_activity_tie_on_monotone_clock_ignores_earlier_raw_stamp(self):
        made, _answer, _morsel = self.opened()
        record = self.record(made)
        folder = self.files_root / 'north'
        key = ('north', made['interview']['id'])
        # Simulate a pinned monotone high-water tie where last_activity_at == bound_issued_at
        # but last_activity_raw is older than bound_issued_raw.
        with self.store.lock:
            interview_links._stamps(self.service)[key] = {
                'last_activity_at': record['bound_issued_at'],
                'last_activity_raw': record['bound_issued_raw'] - 3600,
                'saved_at': None, 'saved_raw': None,
            }
            got = interview_links._activity(self.service, folder, record)
        self.assertEqual((record['bound_issued_at'], record['bound_issued_raw']), got)

    def test_g15_the_session_idles_after_24_hours_of_reads_alone(self):
        made, _answer, morsel = self.opened()
        for hour in range(1, 24):
            self.clock.advance(HOUR)
            self.assertEqual(200, self.me(made, morsel.value)[0], 'hour %d' % hour)
        self.clock.advance(HOUR)
        message = self.assertRefused(self.me(made, morsel.value), 410, 'guest_session_expired')
        self.assertEqual("This interview's session ended after a time with no answer. Ask Cora Lee for a new link.",
                         message)
        self.assertEqual({'link': made['link']['id'], 'state': 'bound'}, self.view(made)[1])
        self.assertRefused(self.write(made, morsel.value, 'pause', {'operation_id': 'op-p'},
                                      csrf=self.record(made)['bound_csrf']), 410, 'guest_session_expired')
        self.assertEqual([], self.lines(made))

    def test_g15_an_answer_refreshes_the_idle_limit(self):
        made, answer, morsel = self.opened()
        self.clock.advance(20 * HOUR)
        self.answer(made, morsel, answer)
        for hour in range(1, 24):
            self.clock.advance(HOUR)
            self.assertEqual(200, self.me(made, morsel.value)[0], 'hour %d after the bind' % (20 + hour))
        self.clock.advance(HOUR)
        self.assertRefused(self.me(made, morsel.value), 410, 'guest_session_expired')

    def test_g15_a_pause_while_paused_refreshes_nothing_and_adds_no_line(self):
        made, answer, morsel = self.opened()
        status, paused, _headers = self.write(made, morsel.value, 'pause', {'operation_id': 'op-p'},
                                              csrf=answer['csrf'])
        self.assertEqual((200, True, False, 'pause'), (status, paused['paused'], paused['replayed'],
                                                        paused['line']['kind']))
        for hour in range(1, 24):
            self.clock.advance(HOUR)
            status, body, _headers = self.write(made, morsel.value, 'pause', {'operation_id': 'op-p-%d' % hour},
                                                csrf=answer['csrf'])
            self.assertEqual((200, {'line': None, 'paused': True, 'replayed': False}), (status, body),
                             'hour %d' % hour)
        self.assertEqual(['pause'], [line['kind'] for line in self.lines(made)])
        self.clock.advance(HOUR)
        self.assertRefused(self.write(made, morsel.value, 'pause', {'operation_id': 'op-p-24'},
                                      csrf=answer['csrf']), 410, 'guest_session_expired')
        self.assertEqual(['pause'], [line['kind'] for line in self.lines(made)])

    def test_g15_a_real_pause_refreshes_the_idle_limit_and_the_absolute_limit_ends_the_session(self):
        self.service.interview_session_idle, self.service.interview_session_absolute = 2 * HOUR, 3 * HOUR
        made, answer, morsel = self.opened()
        self.assertEqual(3 * HOUR, self.record(made)['bound_ttl'])
        self.clock.advance(90 * 60)
        self.assertEqual(200, self.write(made, morsel.value, 'pause', {'operation_id': 'op-p'},
                                         csrf=answer['csrf'])[0])
        self.clock.advance(89 * 60)
        # 2 h 59 m after the bind: the idle limit was refreshed by the real pause, the absolute one is near
        self.assertEqual(200, self.me(made, morsel.value)[0])
        self.clock.advance(60)
        self.assertRefused(self.me(made, morsel.value), 410, 'guest_session_expired')
        self.assertRefused(self.write(made, morsel.value, 'pause', {'operation_id': 'op-p-2'},
                                      csrf=answer['csrf']), 410, 'guest_session_expired')
        self.assertEqual(['pause'], [line['kind'] for line in self.lines(made)])

    def test_g15_a_replayed_write_refreshes_nothing(self):
        made, answer, morsel = self.opened()
        written = self.answer(made, morsel, answer, operation_id='a1')
        self.clock.advance(23 * HOUR)
        # the page sends the same answer again: the line replays, and the idle limit is not moved
        status, replay, _headers = self.write(made, morsel.value, 'answer', {'text': 'The rates.', 'operation_id': 'a1'},
                                              csrf=answer['csrf'])
        self.assertEqual((200, True, written['line']['sequence']), (status, replay['replayed'],
                                                                   replay['line']['sequence']))
        self.clock.advance(HOUR)
        self.assertRefused(self.me(made, morsel.value), 410, 'guest_session_expired')
        self.assertEqual(['question', 'answer'], [line['kind'] for line in self.lines(made)])

    def test_g15_a_new_link_of_the_interview_does_not_inherit_the_old_sessions_activity(self):
        one, answer, morsel = self.opened()
        self.clock.advance(20 * HOUR)
        self.answer(one, morsel, answer, operation_id='a1')
        self.clock.advance(HOUR)
        self.cora = self.session('cora', 'cora-password-1')
        status, two = self.act('reissue', one, expect=201)
        _answer, morsel2, _headers = self.start(two)
        self.assertEqual(200, self.me(two, morsel2.value)[0])
        # 23 h 30 min after the new bind: the earlier link's answer (an hour before it) is not this session's
        # activity, so the idle limit counts from the bind
        self.clock.advance(23 * HOUR + 30 * 60)
        self.assertEqual(200, self.me(two, morsel2.value)[0])
        self.clock.advance(31 * 60)
        self.assertRefused(self.me(two, morsel2.value), 410, 'guest_session_expired')

    def test_the_idle_stamp_is_saved_to_the_folder_and_survives_a_restart(self):
        made, answer, morsel = self.opened()
        ivid = made['interview']['id']
        stamps = self.files_root / 'north' / '.interviews' / ivid / 'guest.json'
        self.assertFalse(stamps.exists())
        self.clock.advance(20 * HOUR)
        self.answer(made, morsel, answer, operation_id='a1')
        saved = json.loads(stamps.read_text(encoding='utf-8'))
        self.assertEqual(interview_store.STAMP_FIELDS, set(saved))
        self.assertEqual(self.clock(), saved['last_activity_raw'])
        self.assertEqual(self.service._expiry_now(), saved['last_activity_at'])
        # within five minutes the stamp stays in memory only
        kept = stamps.read_text(encoding='utf-8')
        self.clock.advance(60)
        self.answer(made, morsel, answer, operation_id='a2')
        self.assertEqual(kept, stamps.read_text(encoding='utf-8'))
        self.clock.advance(301)
        self.answer(made, morsel, answer, operation_id='a3')
        self.assertNotEqual(kept, stamps.read_text(encoding='utf-8'))
        # a service started again reads the stamp: the session lives on the saved activity
        restarted = Service(self.store)
        self.clock.advance(10 * HOUR)
        with self.store.lock:
            self.assertFalse(interview_links._session_expired(restarted, self.files_root / 'north', self.record(made),
                                                              restarted._expiry_now()))
            self.clock.advance(14 * HOUR)
            self.assertTrue(interview_links._session_expired(restarted, self.files_root / 'north', self.record(made),
                                                             restarted._expiry_now()))


class ForgetTests(GuestCase):
    def opened(self):
        made = self.create(check_code=False)
        answer, morsel, _headers = self.start(made)
        return made, answer, morsel

    def test_g17_forget_ends_the_session_pauses_the_interview_and_expires_the_cookie(self):
        made, answer, morsel = self.opened()
        ilid = made['link']['id']
        self.assertEqual(200, self.me(made, morsel.value)[0])
        with self.counting() as writes:
            status, body, headers = self.write(made, morsel.value, 'forget', {'operation_id': 'op-forget'},
                                               csrf=answer['csrf'])
        self.assertEqual((200, {'link': ilid, 'state': 'bound', 'forgotten': True}), (status, body))
        self.assertEqual([1], writes)
        self.assertEqual(['orchestra_guest_%s=; Path=/v1/interview/%s/; Max-Age=0; HttpOnly; SameSite=Strict; '
                          'Secure' % (ilid, ilid)], headers['set-cookie'])
        record = self.record(made)
        self.assertEqual(('bound', None, None, None, None),
                         (record['state'], record['bound_session_hash'], record['bound_csrf'],
                          record['bind_nonce_hash'], record['bind_nonce_until']))
        lines = self.lines(made)
        self.assertEqual([('pause', '', {'id': 'guest:' + ilid, 'name': GUEST_NAME, 'role': 'guest'}, ilid)],
                         [(line['kind'], line['text'], line['author'], line['link_id']) for line in lines])
        # the old cookie, sent again by hand, is refused; the link stays bound and binds no more
        with self.counting() as writes:
            self.assertRefused(self.me(made, morsel.value), 403, 'guest_session_refused')
            self.assertRefused(self.write(made, morsel.value, 'forget', {'operation_id': 'op-again'},
                                          csrf=answer['csrf']), 403, 'guest_session_refused')
            self.assertRefused(self.guest('POST', '/v1/interview/bind', self.bind_body(made)), 409, 'link_used')
            self.assertEqual({'link': ilid, 'state': 'bound'}, self.view(made)[1])
        self.assertEqual(0, len(writes))
        self.assertEqual(1, len(self.lines(made)))

    def test_forget_needs_its_operation_id_and_the_sessions_csrf_value(self):
        made, answer, morsel = self.opened()
        self.assertEqual(200, self.me(made, morsel.value)[0])     # the nonce's clear is not these refusals' write
        held = self.record(made)['bound_session_hash']
        with self.counting() as writes:
            # the interview is not paused, so the pause line is written and its operation id is checked
            self.assertRefused(self.write(made, morsel.value, 'forget', csrf=answer['csrf']), 422, 'invalid')
            self.assertRefused(self.write(made, morsel.value, 'forget', {'operation_id': 'service-op'},
                                          csrf=answer['csrf']), 422, 'invalid')
            self.assertRefused(self.write(made, morsel.value, 'forget', {'operation_id': 'op-f', 'text': 'x'},
                                          csrf=answer['csrf']), 422, 'invalid_payload')
            self.assertRefused(self.write(made, morsel.value, 'forget', {'operation_id': 'op-f'}), 403,
                               'guest_csrf_refused')
        self.assertEqual(0, len(writes))
        self.assertEqual((held, []), (self.record(made)['bound_session_hash'], self.lines(made)))

    def test_forget_while_paused_adds_no_line(self):
        made, answer, morsel = self.opened()
        self.assertEqual(200, self.write(made, morsel.value, 'pause', {'operation_id': 'op-p'},
                                         csrf=answer['csrf'])[0])
        status, body, _headers = self.write(made, morsel.value, 'forget', {'operation_id': 'op-forget'},
                                            csrf=answer['csrf'])
        self.assertEqual((200, {'link': made['link']['id'], 'state': 'bound', 'forgotten': True}), (status, body))
        self.assertEqual(['pause'], [line['kind'] for line in self.lines(made)])
        self.assertEqual('op-p', self.lines(made)[0]['operation_id'])


class WritesTests(GuestCase):
    def test_g19_w1_the_first_read_is_one_write_and_refusals_reads_and_page_loads_are_none(self):
        made = self.create(check_code=False)
        ilid = made['link']['id']
        pending = self.create(check_code=False, label='Another desk')
        _answer, morsel, _headers = self.start(made)
        good = guest_header(ilid, morsel.value)
        # before the session's first read a refused request writes nothing either: the nonce is used
        # up by the first request whose TOKEN authenticates, by no other
        with self.counting() as writes:
            self.assertRefused(self.me(made, morsel.value, cookie=guest_header(ilid, 'x' * 43)), 403,
                               'guest_session_refused')
            self.assertRefused(self.me(made, morsel.value, bearer='x'), 403, 'authorization_refused')
            self.assertRefused(self.me(made, morsel.value, cookie=None), 403, 'guest_session_refused')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])
        with self.counting() as writes:
            self.assertEqual(200, self.me(made, morsel.value)[0])
        self.assertEqual([1], writes)
        self.assertIsNone(self.record(made)['bind_nonce_hash'])
        unknown = {'token': secrets.token_urlsafe(32)}
        with self.counting() as writes:
            # 1,000 reads of the bound link and 1,000 page loads of a link nobody has bound
            for _ in range(1000):
                self.clock.advance(60)
                self.assertEqual(200, self.me(made, morsel.value)[0])
                self.assertEqual('pending', self.view(pending)[1]['state'])
            # 1,000 refused guest requests of every kind: no cookie, a bad cookie, a Bearer header, a bad
            # CSRF value; and 250 page loads of a token this site never made
            for _ in range(250):
                self.clock.advance(31)
                self.assertRefused(self.me(made, morsel.value, cookie=None), 403, 'guest_session_refused')
                self.assertRefused(self.me(made, morsel.value, cookie=guest_header(ilid, 'x' * 43)), 403,
                                   'guest_session_refused')
                self.assertRefused(self.me(made, morsel.value, bearer='x'), 403, 'authorization_refused')
                self.assertRefused(self.write(made, morsel.value, 'answer', {'text': 'x', 'operation_id': 'op-1'},
                                              cookie=good, csrf='x' * 43), 403, 'guest_csrf_refused')
                self.assertRefused(self.view(unknown), 404, 'link_not_found')
            self.assertEqual('pending', self.record(pending)['state'])
        self.assertEqual(0, len(writes))
        self.assertEqual([], self.denied())
        self.assertEqual([], self.audit('interviews.revoked'))

    def test_m2_p2a_switch_off_refusal_writes_nothing_and_keeps_bind_nonce(self):
        made = self.create(check_code=False)
        nonce = self.nonce()
        _answer, morsel, _headers = self.start(made, nonce=nonce)
        self.backend.interview_links_enabled = False
        with self.counting() as writes:
            self.assertRefused(self.me(made, morsel.value), 403, 'interview_links_disabled')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])
        self.backend.interview_links_enabled = True
        status, retried, _headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce))
        self.assertEqual(200, status, retried)

    def test_m2_p2b_bad_csrf_refusal_writes_nothing_and_keeps_bind_nonce(self):
        made = self.create(check_code=False)
        nonce = self.nonce()
        _answer, morsel, _headers = self.start(made, nonce=nonce)
        with self.counting() as writes:
            self.assertRefused(
                self.write(made, morsel.value, 'answer', {'text': 'hello', 'operation_id': 'op-bad-csrf'},
                           csrf='wrong-' + 'x' * 30),
                403, 'guest_csrf_refused')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])
        status, retried, _headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce))
        self.assertEqual(200, status, retried)

    def test_m2_p2c_expired_or_closed_refusal_writes_nothing_and_keeps_bind_nonce(self):
        made = self.create(check_code=False)
        made2 = self.create(check_code=False, label='Closed desk')
        nonce = self.nonce()
        _answer, morsel, _headers = self.start(made, nonce=nonce)
        nonce2 = self.nonce()
        _answer2, morsel2, _headers2 = self.start(made2, nonce=nonce2)
        interview_store.close(self.files_root / 'north', made2['interview']['id'])
        with self.counting() as writes:
            self.assertRefused(self.me(made2, morsel2.value), 410, 'interview_closed')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made2)['bind_nonce_hash'])

        self.clock.advance(25 * HOUR)
        with self.counting() as writes:
            self.assertRefused(self.me(made, morsel.value), 410, 'guest_session_expired')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])

    def test_r4_n3_p2d_refused_csrf_valid_writes_write_nothing_and_keep_bind_nonce(self):
        made = self.create(check_code=False, label='P2d desk')
        self.question(made, 'First question?', 'op-q-p2d')
        nonce = self.nonce()
        answer, morsel, _headers = self.start(made, nonce=nonce)
        csrf = answer['csrf']
        # 422 body validation refusal (Probe P2d): valid CSRF, text=None -> 0 writes, nonce kept.
        with self.counting() as writes:
            self.assertRefused(
                self.write(made, morsel.value, 'answer', {'text': None, 'operation_id': 'op-p2d-null'}, csrf=csrf),
                422, 'invalid')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])
        # 429 write-rate refusal right after (same clock): 0 writes, nonce still kept.
        with self.counting() as writes:
            self.assertRefused(
                self.write(made, morsel.value, 'answer', {'text': 'Too fast.', 'operation_id': 'op-p2d-rate'},
                           csrf=csrf),
                429, 'interview_rate_limited')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])
        # 409 message-cap refusal once pacing window passes: 0 writes, nonce still kept.
        self.clock.advance(interview_links.GUEST_WRITE_INTERVAL + 1)
        with mock.patch.object(interview_links, 'GUEST_WRITE_LIMIT', 0), self.counting() as writes:
            self.assertRefused(
                self.write(made, morsel.value, 'answer', {'text': 'Over cap.', 'operation_id': 'op-p2d-cap'},
                           csrf=csrf),
                409, 'conflict')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made)['bind_nonce_hash'])
        # Same-nonce bind retry still succeeds because no write succeeded yet.
        status, retried, _headers = self.guest('POST', '/v1/interview/bind', self.bind_body(made, nonce=nonce))
        self.assertEqual(200, status, retried)
        # On a second link, a refused 422 write keeps the nonce and then a valid write spends it.
        made2 = self.create(check_code=False, label='P2d spend desk')
        self.question(made2, 'Second question?', 'op-q-p2d-2')
        nonce2 = self.nonce()
        answer2, morsel2, _headers = self.start(made2, nonce=nonce2)
        with self.counting() as writes:
            self.assertRefused(
                self.write(made2, morsel2.value, 'answer', {'text': None, 'operation_id': 'op-p2d-2-null'},
                           csrf=answer2['csrf']),
                422, 'invalid')
        self.assertEqual(0, len(writes))
        self.assertIsNotNone(self.record(made2)['bind_nonce_hash'])
        self.clock.advance(interview_links.GUEST_WRITE_INTERVAL + 1)
        status, posted, _headers = self.write(
            made2, morsel2.value, 'answer', {'text': 'Accepted answer.', 'operation_id': 'op-p2d-2-ok'},
            csrf=answer2['csrf'])
        self.assertEqual(200, status, posted)
        self.assertIsNone(self.record(made2)['bind_nonce_hash'])
        self.assertRefused(
            self.guest('POST', '/v1/interview/bind', self.bind_body(made2, nonce=nonce2)),
            409, 'link_used')

    def test_r5_n3_already_paused_pause_spends_bind_nonce(self):
        one = self.create(check_code=False, label='Paused nonce desk')
        answer1, morsel1, _headers = self.start(one)
        status, paused1, _headers = self.write(
            one, morsel1.value, 'pause', {'operation_id': 'op-pause-1'}, csrf=answer1['csrf'])
        self.assertEqual((200, True), (status, paused1['paused']))
        self.assertEqual(['pause'], [line['kind'] for line in self.lines(one)])
        # Reissue a new link on the already-paused interview and bind it; send pause as the first post-bind request.
        _status, two = self.act('reissue', one, expect=201)
        nonce2 = self.nonce()
        answer2, morsel2, _headers = self.start(two, nonce=nonce2)
        self.assertIsNotNone(self.record(two)['bind_nonce_hash'])
        status, paused2, _headers = self.write(
            two, morsel2.value, 'pause', {'operation_id': 'op-pause-2'}, csrf=answer2['csrf'])
        self.assertEqual((200, {'line': None, 'paused': True, 'replayed': False}), (status, paused2))
        self.assertEqual(['pause'], [line['kind'] for line in self.lines(two)])
        self.assertIsNone(self.record(two)['bind_nonce_hash'])
        self.assertIsNone(self.record(two)['bind_nonce_until'])
        saved_two = self.on_disk()['interview_links'][token_hash(two['token'])]
        self.assertIsNone(saved_two['bind_nonce_hash'])
        self.assertIsNone(saved_two['bind_nonce_until'])
        self.assertRefused(
            self.guest('POST', '/v1/interview/bind', self.bind_body(two, nonce=nonce2)),
            409, 'link_used')


class CsrfTests(GuestCase):
    def test_g20_the_csrf_value_is_each_links_own_and_a_refusal_or_a_closed_link_returns_nothing(self):
        a = self.create(check_code=False, label='Alpha desk')
        b = self.create(check_code=False, label='Beta desk')
        answer_a, morsel_a, _headers = self.start(a)
        answer_b, morsel_b, _headers = self.start(b)
        self.assertNotEqual(answer_a['csrf'], answer_b['csrf'])
        self.question(b, 'Question for B?', 'op-q-b')
        held = (self.record(b)['bound_session_hash'], self.record(b)['bound_csrf'])
        for action, body in (('answer', {'text': 'From A.', 'operation_id': 'op-x'}),
                             ('skip', {'operation_id': 'op-x'}), ('pause', {'operation_id': 'op-x'}),
                             ('forget', {'operation_id': 'op-x'})):
            with self.subTest(action=action):
                message = self.assertRefused(self.write(b, morsel_b.value, action, body, csrf=answer_a['csrf']),
                                             403, 'guest_csrf_refused')
                self.assertEqual(interview_links.CSRF_REFUSED, message)
                self.assertRefused(self.write(b, morsel_b.value, action, body), 403, 'guest_csrf_refused')
        self.assertEqual("The page's security value does not match this interview session. Reload the page.",
                         interview_links.CSRF_REFUSED)
        self.assertEqual(held, (self.record(b)['bound_session_hash'], self.record(b)['bound_csrf']))
        self.assertEqual(['question'], [line['kind'] for line in self.lines(b)])
        # B's own value passes on B, A's on A
        self.assertEqual(200, self.write(b, morsel_b.value, 'pause', {'operation_id': 'op-p'},
                                         csrf=answer_b['csrf'])[0])
        self.assertEqual(200, self.write(a, morsel_a.value, 'pause', {'operation_id': 'op-p'},
                                         csrf=answer_a['csrf'])[0])
        # after a revoke the read says closed, with no value and no transcript
        self.act('revoke', b)
        message = self.assertRefused(self.me(b, morsel_b.value), 410, 'interview_closed')
        self.assertEqual('This interview is closed.', message)
        self.assertRefused(self.write(b, morsel_b.value, 'answer', {'text': 'x', 'operation_id': 'op-x'},
                                      csrf=answer_b['csrf']), 410, 'interview_closed')
        # every guest answer, success and error, is no-store and carries no CORS header
        status, body, headers = self.me(a, morsel_a.value)
        self.assertEqual(200, status)
        self.assertEqual(ME_KEYS, set(body))
        self.assertPrivate((status, body, headers))
        self.assertPrivate(self.view(a))
        self.assertPrivate(self.guest('POST', '/v1/interview/bind', self.bind_body(self.create(check_code=False))))
        self.assertPrivate(self.write(a, morsel_a.value, 'pause', {'operation_id': 'op-p2'}, csrf=answer_a['csrf']))


class HandRunTests(GuestCase):
    def test_g21_a_member_interviews_by_hand_and_the_guest_answers_under_their_own_name(self):
        made = self.create(check_code=False)
        ilid = made['link']['id']
        answer, morsel, _headers = self.start(made)
        status, body, _headers = self.me(made, morsel.value)
        self.assertEqual((200, {'link': ilid, 'state': 'bound', 'csrf': answer['csrf'], 'label': LABEL,
                                'intro': INTRO, 'paused': False, 'progress': None, 'open_question': None,
                                'messages': [], 'summary': None}), (status, body))
        question = self.question(made, 'What did the desk get wrong?', 'op-q1')
        self.clock.advance(3)
        status, body, _headers = self.me(made, morsel.value)
        self.assertEqual((question['text'], ['question']),
                         (body['open_question']['text'], [line['kind'] for line in body['messages']]))
        self.assertEqual({'id': self.ids['cora'], 'name': 'Cora Lee', 'role': 'coordinator'},
                         body['messages'][0]['author'])
        # an answer closes the question, under the guest's own name
        status, written, _headers = self.write(made, morsel.value, 'answer', {'text': 'The rates.', 'operation_id': 'op-a1'},
                                               csrf=answer['csrf'])
        self.assertEqual((200, False, False), (status, written['replayed'], written['paused']))
        line = written['line']
        self.assertEqual({'id': 'guest:' + ilid, 'name': GUEST_NAME, 'role': 'guest'}, line['author'])
        self.assertEqual((ilid, 'answer', 'The rates.', 2, 'op-a1'),
                         (line['link_id'], line['kind'], line['text'], line['sequence'], line['operation_id']))
        self.clock.advance(3)
        self.assertIsNone(self.me(made, morsel.value)[1]['open_question'])
        # nothing is open: a skip is refused, and a pause is a line
        self.assertRefused(self.write(made, morsel.value, 'skip', {'operation_id': 'op-s'}, csrf=answer['csrf']),
                           409, 'no_open_question')
        self.question(made, 'And the hand-over?', 'op-q2')
        self.clock.advance(2)
        status, skipped, _headers = self.write(made, morsel.value, 'skip', {'operation_id': 'op-s2'},
                                               csrf=answer['csrf'])
        self.assertEqual((200, 'skip', '', False), (status, skipped['line']['kind'], skipped['line']['text'],
                                                    skipped['paused']))
        # the same operation id replays the line and writes nothing
        with self.counting() as writes:
            status, replay, _headers = self.write(made, morsel.value, 'answer',
                                                  {'text': 'The rates.', 'operation_id': 'op-a1'}, csrf=answer['csrf'])
        self.assertEqual((0, 200, True, 2), (len(writes), status, replay['replayed'], replay['line']['sequence']))
        self.clock.advance(2)
        status, paused, _headers = self.write(made, morsel.value, 'pause', {'operation_id': 'op-p'},
                                              csrf=answer['csrf'])
        self.assertEqual((200, True, False, 'pause'), (status, paused['paused'], paused['replayed'],
                                                        paused['line']['kind']))
        status, body, _headers = self.me(made, morsel.value)
        self.assertIs(body['paused'], True)
        self.assertEqual(['question', 'answer', 'question', 'skip', 'pause'],
                         [line['kind'] for line in body['messages']])
        self.assertEqual([line['text'] for line in body['messages']], [line['text'] for line in self.lines(made)])


class UnitTests(unittest.TestCase):
    def test_guest_csrf_ok_compares_this_links_value_only(self):
        record = {'bound_csrf': 'a' * 43}
        self.assertTrue(interview_links.guest_csrf_ok('a' * 43, record))
        for supplied in ('a' * 42, 'a' * 44, 'b' * 43, None, 5, '', 'a' * 43 + 'é', ['a' * 43]):
            with self.subTest(supplied=supplied):
                self.assertFalse(interview_links.guest_csrf_ok(supplied, record))
        self.assertFalse(interview_links.guest_csrf_ok('a' * 43, {'bound_csrf': None}))
        self.assertFalse(interview_links.guest_csrf_ok(None, {'bound_csrf': None}))

    def test_session_lines_shows_this_sessions_lines_and_the_members_since_the_last_other_guest(self):
        question = {'kind': 'question'}
        lines = [question, {'kind': 'answer', 'link_id': 'il-a'}, question, {'kind': 'skip', 'link_id': 'il-b'},
                 question, {'kind': 'pause', 'link_id': 'il-b'}, question]
        # from after the last line another link's guest wrote: the member's lines since then are this guest's
        self.assertEqual(lines[2:], interview_links.session_lines(lines, 'il-b'))
        self.assertEqual(lines[6:], interview_links.session_lines(lines, 'il-a'))
        self.assertEqual(lines[6:], interview_links.session_lines(lines, 'il-c'))
        self.assertEqual([question, {'kind': 'answer', 'link_id': 'il-a'}, question],
                         interview_links.session_lines([question, lines[1], question], 'il-a'))
        self.assertEqual([], interview_links.session_lines([], 'il-a'))
        self.assertEqual([question, question], interview_links.session_lines([question, question], 'il-a'))

    def test_browser_family_is_a_coarse_name_of_the_user_agent(self):
        for agent, family in ((FIREFOX, 'Firefox'), ('Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/128.0 Safari/537.36 Edg/128.0', 'Edge'),
                              ('Mozilla/5.0 (X11) Chrome/113.0 Safari/537.36 OPR/99.0', 'Opera'),
                              ('Mozilla/5.0 Chrome/128.0', 'Chrome'),
                              ('Mozilla/5.0 Safari/605.1', 'Safari'), ('curl/8.5.0', 'curl'), ('Wget/1.21', 'wget'),
                              ('Python-urllib/3.10', 'python'), ('python-requests/2.32', 'python'),
                              ('SomethingElse/1', 'other'), (None, 'none'), ('', 'none'), (7, 'none')):
            with self.subTest(agent=agent):
                self.assertEqual(family, interview_links.browser_family(agent))

    def test_guest_cookie_is_named_for_the_link_and_ends_with_max_age_zero(self):
        self.assertEqual('orchestra_guest_il-0123456789ab=tok; Path=/v1/interview/il-0123456789ab/; HttpOnly; '
                         'SameSite=Strict; Secure', interview_links.guest_cookie('il-0123456789ab', 'tok'))
        self.assertEqual('orchestra_guest_il-0123456789ab=; Path=/v1/interview/il-0123456789ab/; Max-Age=0; '
                         'HttpOnly; SameSite=Strict; Secure', interview_links.guest_cookie('il-0123456789ab'))
        self.assertEqual('/v1/interview/il-0123456789ab/', interview_links.guest_path('il-0123456789ab'))

    def test_check_transport_decides_tls_then_readiness_then_the_origin(self):
        expected = 'https://kit.example'
        self.assertIsNone(interview_links.check_transport(True, 'https://kit.example', None, expected))
        self.assertIsNone(interview_links.check_transport(True, 'HTTPS://Kit.Example:443', 'cross-site', expected))
        self.assertIsNone(interview_links.check_transport(True, None, 'same-origin', expected))
        for origin, fetch_site in (('https://kit.example:8443', None), ('null', None), ('https://evil.example', 'same-origin'),
                                   (None, 'cross-site'), (None, 'same-site'), (None, None), ('', None),
                                   ('https://kit.example/', None)):
            with self.subTest(origin=origin, fetch_site=fetch_site):
                with self.assertRaises(HttpError) as raised:
                    interview_links.check_transport(True, origin, fetch_site, expected)
                self.assertEqual((403, 'origin_refused'), (raised.exception.status, raised.exception.code))
        for secure, origin, fetch_site, expected_origin, answer in (
                (False, 'https://evil.example', None, expected, (403, 'https_required')),
                (False, None, None, None, (403, 'https_required')),
                (True, 'https://kit.example', None, None, (503, 'interview_links_unavailable')),
                (True, None, 'same-origin', None, (503, 'interview_links_unavailable')),
                ('https', 'https://kit.example', None, expected, (403, 'https_required'))):
            with self.subTest(secure=secure, origin=origin, expected=expected_origin):
                with self.assertRaises(HttpError) as raised:
                    interview_links.check_transport(secure, origin, fetch_site, expected_origin)
                self.assertEqual(answer, (raised.exception.status, raised.exception.code))

    def test_session_lives_is_one_rule_for_the_idle_and_absolute_limits(self):
        self.assertEqual((DAY, 7 * DAY), interview_links.session_lives())
        self.assertEqual((DAY, 7 * DAY), interview_links.session_lives(None, None))
        self.assertEqual((HOUR, DAY), interview_links.session_lives(HOUR, DAY))
        self.assertEqual((72 * HOUR, 14 * DAY), interview_links.session_lives(72 * HOUR, 14 * DAY))
        self.assertEqual((DAY, 72 * HOUR), interview_links.session_lives(absolute=72 * HOUR))
        for idle, absolute in ((HOUR - 1, None), (72 * HOUR + 1, None), (None, DAY - 1), (None, 14 * DAY + 1),
                               (72 * HOUR, DAY), (DAY, DAY - 1), (True, None), (None, False), (3600.0, None),
                               ('3600', None), (0, None), (None, -1)):
            with self.subTest(idle=idle, absolute=absolute):
                with self.assertRaises(ValueError) as raised:
                    interview_links.session_lives(idle, absolute)
                self.assertEqual(interview_links.SESSION_LIFE_REFUSAL, str(raised.exception))
        self.assertEqual('The guest interview session\'s life must be an idle limit from 1 to 72 hours and an '
                         'absolute limit from 1 to 14 days, the absolute one never shorter than the idle one.',
                         interview_links.SESSION_LIFE_REFUSAL)

    def test_origin_form_keeps_one_form_and_public_origin_problem_names_the_fault(self):
        self.assertEqual('https://kit.example', server_address.origin_form('https://kit.example'))
        self.assertEqual('https://kit.example:8443', server_address.origin_form('https://kit.example:8443'))
        self.assertEqual('https://kit.example', server_address.origin_form('HTTPS://Kit.Example:443'))
        self.assertEqual('https://[2001:db8::1]:8443', server_address.origin_form('https://[2001:0DB8::0001]:8443'))
        for value in (None, 443, '', 'http://kit.example', 'https://kit.example/', 'https://kit.example:0',
                      'https://kit.example:65536', 'https://', 'https://kit.example/path', 'https://[12345]',
                      'https://kit.example?x=1', 'https://user@kit.example', 'https://kit.example#x',
                      'https://kit.example:0443x', ' https://kit.example'):
            with self.subTest(value=value):
                self.assertIsNone(server_address.origin_form(value))
        problem = server_address.public_origin_problem
        self.assertIsNone(problem('https://kit.example', 'the service start (--public-origin)'))
        self.assertIsNone(problem('https://kit.example:8443', 'the office configuration (office.json)',
                                  setting='public_origin'))
        self.assertEqual('public_origin from the service start (--public-origin) must start with https:// '
                         '(got http://kit.example).', problem('http://kit.example', 'the service start (--public-origin)'))
        self.assertEqual('public_origin from the service start (--public-origin) must be an https origin with a host '
                         'and an optional port, and no path, query or fragment (got https://kit.example/).',
                         problem('https://kit.example/', 'the service start (--public-origin)'))
        self.assertEqual("public_origin from the service start (--public-origin) has the character '?', which an "
                         "origin may not hold: give an https origin with a host and an optional port, and no path, "
                         "query or fragment (got https://kit.example?x=1).",
                         problem('https://kit.example?x=1', 'the service start (--public-origin)'))
        self.assertEqual('public_origin from the service start (--public-origin) has a port outside 1..65535 '
                         '(got https://kit.example:0).', problem('https://kit.example:0', 'the service start (--public-origin)'))
        self.assertEqual('public_origin from the service start (--public-origin) has a bracketed host that is not an '
                         'IPv6 address (got https://[12345]).', problem('https://[12345]', 'the service start (--public-origin)'))
        self.assertEqual("public_origin from the service start (--public-origin) must be an https origin, got ''.",
                         problem('', 'the service start (--public-origin)'))
        self.assertEqual('public_origin from the service start (--public-origin) must be an https origin, got None.',
                         problem(None, 'the service start (--public-origin)'))
        self.assertIsNone(server_address.public_url_problem('https://kit.example/path', 'x'))


class ServiceSettingsTests(GuestCase):
    def test_the_service_reads_the_session_life_and_the_public_origin(self):
        self.assertEqual((DAY, 7 * DAY), (self.service.interview_session_idle, self.service.interview_session_absolute))
        self.assertIsNone(Service(self.store).public_origin)
        short = Service(self.store, interview_session_idle=HOUR, interview_session_absolute=DAY, public_origin='HTTPS://Kit.Example:443')
        self.assertEqual((HOUR, DAY, 'https://kit.example'), (short.interview_session_idle,
                                                               short.interview_session_absolute, short.public_origin))
        self.assertEqual('https://kit.example:8443', Service(self.store, public_origin=ORIGIN).public_origin)
        self.assertIsNone(Service(self.store, public_origin=None).public_origin)
        self.assertIsNone(Service(self.store, public_origin='').public_origin)
        for bad in ('http://kit.example', 'https://kit.example/', 443, 'https://', 'https://kit.example:0'):
            with self.subTest(public_origin=bad):
                with self.assertRaises(ValueError) as raised:
                    Service(self.store, public_origin=bad)
                self.assertTrue(str(raised.exception).startswith('public_origin from the service start (--public-origin)'),
                                str(raised.exception))
        for idle, absolute in ((HOUR - 1, None), (None, DAY - 1), (72 * HOUR, DAY), ('60', None)):
            with self.subTest(idle=idle, absolute=absolute):
                with self.assertRaises(ValueError) as raised:
                    Service(self.store, interview_session_idle=idle, interview_session_absolute=absolute)
                self.assertEqual(interview_links.SESSION_LIFE_REFUSAL, str(raised.exception))

    def test_the_flags_reach_the_service_and_a_refused_one_stops_before_the_state_is_opened(self):
        service = self.started('--public-origin', ORIGIN, '--interview-session-idle-minutes', '120',
                               '--interview-session-absolute-hours', '48')
        self.assertEqual(('https://kit.example:8443', 2 * HOUR, 2 * DAY),
                         (service.public_origin, service.interview_session_idle, service.interview_session_absolute))
        service = self.started()
        self.assertEqual((None, DAY, 7 * DAY),
                         (service.public_origin, service.interview_session_idle, service.interview_session_absolute))
        service = self.started('--interview-session-idle-minutes', '60')
        self.assertEqual((HOUR, 7 * DAY), (service.interview_session_idle, service.interview_session_absolute))
        service = self.started('--interview-session-absolute-hours', '336')
        self.assertEqual((DAY, 14 * DAY), (service.interview_session_idle, service.interview_session_absolute))
        service = self.started('--public-origin', 'https://Kit.Example:443')
        self.assertEqual('https://kit.example', service.public_origin)
        for index, (case, said) in enumerate((
                (('--interview-session-idle-minutes', '59'), interview_links.SESSION_LIFE_REFUSAL),
                (('--interview-session-idle-minutes', '4321'), interview_links.SESSION_LIFE_REFUSAL),
                (('--interview-session-absolute-hours', '23'), interview_links.SESSION_LIFE_REFUSAL),
                (('--interview-session-absolute-hours', '337'), interview_links.SESSION_LIFE_REFUSAL),
                (('--interview-session-idle-minutes', '2880', '--interview-session-absolute-hours', '24'),
                 interview_links.SESSION_LIFE_REFUSAL),
                (('--interview-session-idle-minutes', 'x'), None),
                (('--interview-session-absolute-hours', '48.5', ), None),
                (('--public-origin', 'http://kit.example'),
                 'public_origin from the service start (--public-origin) must start with https:// (got http://kit.example).'),
                (('--public-origin', 'https://kit.example/'),
                 'public_origin from the service start (--public-origin) must be an https origin with a host and an '
                 'optional port, and no path, query or fragment (got https://kit.example/).'))):
            with self.subTest(flags=case):
                state = self.tmp / ('never-opened-%d.json' % index)
                printed = io.StringIO()
                with contextlib.redirect_stderr(printed), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as exit_:
                        http_service.main(['--state', str(state), '--no-web'] + list(case))
                self.assertEqual(2, exit_.exception.code)
                self.assertFalse(state.exists(), 'the state store is opened only after the settings are read')
                if said is not None:
                    self.assertIn(said, printed.getvalue())

    def test_the_help_names_the_new_flags_with_their_bounds(self):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            with self.assertRaises(SystemExit) as exit_:
                http_service.main(['--help'])
        self.assertEqual(0, exit_.exception.code)
        help_text = printed.getvalue()
        for flag in ('--public-origin', '--interview-session-idle-minutes', '--interview-session-absolute-hours'):
            self.assertIn(flag, help_text)
        self.assertIn('60 to 4320', help_text)
        self.assertIn('24 to 336', help_text)
        self.assertIn('https://host:port', help_text)
        self.assertIn('Origin header', help_text)

    def test_f_should4_member_list_names_missing_public_origin_or_https_prerequisite(self):
        # Without public_origin configured, the inviter's list reports bind_ready=False and names --public-origin.
        self.service.public_origin = None
        status, listed, _ = self.guest('GET', '/v1/projects/north/interviews',
                                       extra={'Cookie': 'orchestra_session=' + self.cora})
        self.assertEqual(200, status, listed)
        self.assertIs(listed['bind_ready'], False)
        self.assertEqual(interview_links.NO_PUBLIC_ORIGIN, listed['not_ready_sentence'])
        self.assertIn('--public-origin', listed['not_ready_sentence'])
        # With public_origin set but over plain HTTP, it names HTTPS.
        self.service.public_origin = ORIGIN
        status, plain_listed, _ = self.guest('GET', '/v1/projects/north/interviews', secure=False,
                                             extra={'Cookie': 'orchestra_session=' + self.cora})
        self.assertEqual(200, status, plain_listed)
        self.assertIs(plain_listed['bind_ready'], False)
        self.assertEqual(interview_links.HTTPS_REQUIRED, plain_listed['not_ready_sentence'])
        # With both public_origin and HTTPS, bind_ready=True and not_ready_sentence is None.
        status, ready_listed, _ = self.guest('GET', '/v1/projects/north/interviews',
                                             extra={'Cookie': 'orchestra_session=' + self.cora})
        self.assertEqual(200, status, ready_listed)
        self.assertIs(ready_listed['bind_ready'], True)
        self.assertIsNone(ready_listed['not_ready_sentence'])


@unittest.skipUnless(os.name == 'posix', 'The office supervisor imports POSIX fcntl')
class OfficeSettingsTests(GuestCase):
    def settings_of(self, **more):
        from office_service import service_config

        config = self.tmp / 'office.json'
        config.write_text(json.dumps(dict({'schema_version': 1}, **more)), encoding='utf-8')
        return service_config(config)

    def command_of(self, settings):
        from office_service import web_command

        return web_command(settings, Path('/tmp/root'), 8443, '/usr/bin/python3', Path('/tmp/http_service.py'))

    def test_the_office_configuration_reads_and_forwards_the_public_origin_and_the_session_life(self):
        settings = self.settings_of(public_origin='HTTPS://Kit.Example:443', interview_session_idle_minutes=120,
                                    interview_session_absolute_hours=48)
        self.assertEqual('HTTPS://Kit.Example:443', settings['public_origin'])
        command = self.command_of(settings)
        self.assertEqual(('https://kit.example', '120', '48'),
                         (command[command.index('--public-origin') + 1],
                          str(command[command.index('--interview-session-idle-minutes') + 1]),
                          str(command[command.index('--interview-session-absolute-hours') + 1])))
        # one key alone forwards both, with the default for the other
        command = self.command_of(self.settings_of(interview_session_idle_minutes=60))
        self.assertEqual(('60', '168'), (str(command[command.index('--interview-session-idle-minutes') + 1]),
                                         str(command[command.index('--interview-session-absolute-hours') + 1])))
        command = self.command_of(self.settings_of(interview_session_absolute_hours=336))
        self.assertEqual(('1440', '336'), (str(command[command.index('--interview-session-idle-minutes') + 1]),
                                           str(command[command.index('--interview-session-absolute-hours') + 1])))
        # no key, no flag
        command = self.command_of(self.settings_of())
        for flag in ('--public-origin', '--interview-session-idle-minutes', '--interview-session-absolute-hours'):
            self.assertNotIn(flag, command)
        self.assertNotIn('public_origin', self.settings_of())

    def test_the_office_configuration_refuses_what_the_flags_refuse(self):
        for more in ({'public_origin': 'http://kit.example'}, {'public_origin': 'https://kit.example/'},
                     {'public_origin': 'https://kit.example:0'},
                     {'interview_session_idle_minutes': 59}, {'interview_session_idle_minutes': 4321},
                     {'interview_session_idle_minutes': True}, {'interview_session_idle_minutes': '60'},
                     {'interview_session_idle_minutes': 60.0},
                     {'interview_session_absolute_hours': 23}, {'interview_session_absolute_hours': 337},
                     {'interview_session_idle_minutes': 4320, 'interview_session_absolute_hours': 24}):
            with self.subTest(more=more):
                with self.assertRaises(ValueError) as raised:
                    self.settings_of(**more)
                message = str(raised.exception)
                self.assertTrue(message.startswith('public_origin from the office configuration (office.json)')
                                or message == interview_links.SESSION_LIFE_REFUSAL, message)
        self.assertEqual('public_origin from the office configuration (office.json) must start with https:// '
                         '(got http://kit.example).',
                         str(self.refused(public_origin='http://kit.example')))

    def refused(self, **more):
        try:
            self.settings_of(**more)
        except ValueError as error:
            return error
        self.fail('not refused: %r' % (more,))


if __name__ == '__main__':
    unittest.main()
