"""End-to-end pins for kittrial-5bb.650.2: look-it-up-first project search,
authorization, owner-facts contract, CLI/HTTP parity, guidance, and repeat metrics.
"""
import importlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))
if str(KIT / 'tests') not in sys.path:
    sys.path.insert(0, str(KIT / 'tests'))

import briefing
import client
import host_notes
import http_client
import http_service
import owner_ledger
from http_auth import Service, Store
from test_http_service import ServerHarness
from test_vscode_setup import SETUP_JS, run_node_module

try:
    import endpoint
except ModuleNotFoundError as error:
    if error.name != 'fcntl':
        raise
    endpoint = None

#: kittrial-5bb.650.2 r5: the pin this run was started with, read before the discovery below may
#: set ORCHESTRA_BD_BIN for the other native tests. Only a pin runs the composed real-bd case;
#: unpinned, it skips with its reason; pinned, a missing piece FAILS it (never a silent skip).
PINNED_BD_BIN = os.environ.get('ORCHESTRA_BD_BIN')

if not os.environ.get('ORCHESTRA_BD_BIN'):
    for _candidate in ('/opt/orchestra-bd/bin/bd', str(KIT.parent / '.tmp' / 'runtime' / 'bin' / 'bd')):
        if Path(_candidate).is_file():
            os.environ['ORCHESTRA_BD_BIN'] = _candidate
            break

import test_bd_label_aliases as rb
import test_claim_held as held

if rb.BD is None and os.environ.get('ORCHESTRA_BD_BIN'):
    rb.BD = Path(os.environ['ORCHESTRA_BD_BIN'])


def _doc(kind, rid, title, text, *, status='open', authority='counts', current=True,
         date='2026-12-03T12:00:00Z', date_source='attestation', digest='a' * 64, **extra):
    row = dict(kind=kind, id=rid, title=title, text=text, status=status, authority=authority,
               current=current, date=date, date_source=date_source, digest=digest)
    row.update(extra)
    return row


def _source(items=(), *, status='complete', issues=(), generation=None):
    if generation is None and status != 'unavailable':
        import hashlib
        blob = json.dumps({'status': status, 'issues': sorted(issues), 'items': list(items)},
                          sort_keys=True, separators=(',', ':')).encode('utf-8')
        generation = hashlib.sha256(blob).hexdigest()
    return {'status': status, 'issues': list(issues), 'items': list(items), 'generation': generation}


class LookupEngineTests(unittest.TestCase):
    """Query validation, literal normalization, ranking, ties, escaping, and page bounds."""

    def mod(self):
        self.assertIsNotNone(importlib.util.find_spec('lookup'), 'lookup module is not implemented yet')
        return importlib.import_module('lookup')

    def test_query_validation_rejects_bad_inputs_without_echoing_query_text(self):
        mod = self.mod()
        canary = 'secret-canary-phrase-xyz'
        for bad in (
            {},  # neither q nor id
            {'q': ''},
            {'q': '   '},
            {'q': 'a' * 161},
            {'q': 'one two three four five six seven eight nine'},  # >8 terms
            {'q': 'bad\nline ' + canary},
            {'q': 'ok', 'project': 'alpha'},
            {'q': 'ok', 'projects': ['alpha']},
            {'q': 'ok', 'path': '/etc/passwd'},
            {'q': 'ok', 'kinds': []},
            {'q': 'ok', 'kinds': ['decision', 'decision']},
            {'q': 'ok', 'kinds': ['unknown']},
            {'q': 'ok', 'kinds': ['decision'], 'subject_id': 'acct_1'},
            {'q': 'ok', 'kinds': ['decision'], 'status': ['bogus-status']},
            {'q': 'ok', 'kinds': ['decision'], 'status': ['open', 'open']},
            {'q': 'ok', 'stated_after': '2026-12-10', 'stated_before': '2026-12-01'},
            {'q': 'ok', 'stated_after': 'not-a-date'},
            {'q': 'ok', 'limit': 0},
            {'q': 'ok', 'limit': 51},
            {'q': 'ok', 'limit': True},
            {'q': 'ok', 'history': 'yes'},
            {'q': 'ok', 'extra_field': 1},
            {'id': '../escape'},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception) as caught:
                    mod.validate_query(bad)
                self.assertNotIn(canary, str(caught.exception))

        # Explicit ID without q is valid; wildcards are literal characters, never glob/regex.
        ok_id = mod.validate_query({'id': 'north-dec-1'})
        self.assertEqual('north-dec-1', ok_id['id'])
        self.assertIsNone(ok_id['q'])
        ok_lit = mod.validate_query({'q': 'alpha.* beta?'})
        self.assertEqual(['alpha.*', 'beta?'], ok_lit['terms'])

    def test_ranking_bands_title_priority_current_status_utc_ties_and_unicode(self):
        mod = self.mod()
        # Exact ID/key beats exact phrase beats all-tokens; within band: title > current > date DESC > kind ASC > id ASC.
        items_dec = [
            _doc('decision', 'north-dec-exact', 'Unrelated title', 'General body text',
                 status='open', authority='counts', current=True, date='2026-12-01T00:00:00Z'),
            _doc('decision', 'north-dec-phrase-body', 'Other heading', 'Use the Café Schedule every Tuesday',
                 status='open', authority='counts', current=True, date='2026-12-05T00:00:00Z'),
            _doc('decision', 'north-dec-phrase-title-stale', 'Café Schedule policy', 'Old text',
                 status='open', authority='attestation-stale', current=False, date='2026-12-06T00:00:00Z'),
            _doc('decision', 'north-dec-phrase-title-cur-a', 'Café Schedule policy', 'Active text A',
                 status='open', authority='counts', current=True, date='2026-12-04T00:00:00Z'),
            _doc('decision', 'north-dec-phrase-title-cur-b', 'Café Schedule policy', 'Active text B',
                 status='open', authority='counts', current=True, date='2026-12-04T00:00:00Z'),
            _doc('decision', 'north-dec-tokens', 'Schedule notes', 'Approved at the cafe desk',
                 status='open', authority='counts', current=True, date='2026-12-07T00:00:00Z'),
        ]
        items_req = [
            _doc('requirement', 'north-req-1', 'Café Schedule policy', 'Requirement body',
                 status='accepted', authority='validated-acceptance', current=True,
                 date='2026-12-04T00:00:00Z', date_source='acceptance', key='REQ-CAFE', revision=2,
                 record_kind='requirement'),
        ]
        sources = {
            'decision': _source(items_dec),
            'requirement': _source(items_req),
        }
        # Exact ID query matches exact ID first
        by_id = mod.search_sources('north', mod.validate_query({'id': 'north-dec-exact'}), sources,
                                   principal_key='u:1', cursor_key='k' * 64)
        self.assertEqual(['north-dec-exact'], [h['id'] for h in by_id['items']])

        # Exact key query matches requirement key
        by_key = mod.search_sources('north', mod.validate_query({'id': 'REQ-CAFE'}), sources,
                                    principal_key='u:1', cursor_key='k' * 64)
        self.assertEqual(['north-req-1'], [h['id'] for h in by_key['items']])

        # Accent-insensitive and case-insensitive phrase/token matching preserves original display text
        found = mod.search_sources('north', mod.validate_query({'q': 'cafe schedule'}), sources,
                                   principal_key='u:1', cursor_key='k' * 64)
        ids = [h['id'] for h in found['items']]
        # Band 1 (phrase in title, current, date 2026-12-04): decision before requirement, then id ASC
        # Then Band 1 (phrase in title, stale), then phrase in body, then all tokens split across title+body
        self.assertEqual([
            'north-dec-phrase-title-cur-a',
            'north-dec-phrase-title-cur-b',
            'north-req-1',
            'north-dec-phrase-title-stale',
            'north-dec-phrase-body',
            'north-dec-tokens',
        ], ids)
        # Original display text (accented Café) preserved; never collapsed distinct records with identical text
        self.assertEqual('Café Schedule policy', found['items'][0]['title'])
        self.assertEqual(2, sum(1 for h in found['items']
                                if h['id'] in ('north-dec-phrase-title-cur-a', 'north-dec-phrase-title-cur-b')))

    def test_hit_shape_line_escaping_180_cap_and_dedup_by_source_and_id(self):
        mod = self.mod()
        long_text = 'Venue\tpolicy\nline2\u202e\x1b ' + 'word ' * 60
        dup_a = _doc('decision', 'north-dup', 'Venue\tTitle', long_text, revision=1)
        dup_b = _doc('decision', 'north-dup', 'Venue\tTitle', long_text, revision=1)
        sources = {'decision': _source([dup_a, dup_b])}
        ans = mod.search_sources('north', mod.validate_query({'q': 'venue policy'}), sources,
                                 principal_key='u:1', cursor_key='k' * 64)
        self.assertEqual(1, len(ans['items']))
        hit = ans['items'][0]
        self.assertEqual('decision', hit['kind'])
        self.assertEqual('north-dup', hit['id'])
        self.assertEqual('2026-12-03T12:00:00Z', hit['date'])
        self.assertEqual('attestation', hit['date_source'])
        self.assertEqual('open', hit['status'])
        self.assertEqual('counts', hit['authority'])
        self.assertTrue(hit['current'])
        self.assertLessEqual(len(hit['line']), 180)
        self.assertNotRegex(hit['line'], r'[\n\r\t\x1b\u202e]')
        self.assertEqual('/v1/projects/north/decisions/north-dup/attestation', hit['link'])
        self.assertEqual('data', hit['framing'])
        self.assertEqual('a' * 64, hit['digest'])

    def test_pagination_64k_cap_signed_cursor_and_generation_restart(self):
        mod = self.mod()
        items = [_doc('decision', f'north-d-{i:03d}', f'Venue item {i}', 'Shared venue token ' + 'x' * 150,
                      date=f'2026-12-{(i % 28) + 1:02d}T00:00:00Z') for i in range(60)]
        sources = {'decision': _source(items)}
        q = mod.validate_query({'q': 'venue', 'limit': 10})
        page1 = mod.search_sources('north', q, sources, principal_key='u:1', cursor_key='k' * 64)
        self.assertEqual(10, len(page1['items']))
        self.assertIsNotNone(page1['next_cursor'])
        q2 = mod.validate_query({'q': 'venue', 'limit': 10, 'cursor': page1['next_cursor']})
        page2 = mod.search_sources('north', q2, sources, principal_key='u:1', cursor_key='k' * 64)
        self.assertEqual(10, len(page2['items']))
        self.assertTrue(set(h['id'] for h in page1['items']).isdisjoint(h['id'] for h in page2['items']))

        # Cursor bound to caller, project, query, and generation
        with self.assertRaises(Exception):
            mod.search_sources('north', q2, sources, principal_key='u:other', cursor_key='k' * 64)
        with self.assertRaises(Exception):
            mod.search_sources('south', q2, sources, principal_key='u:1', cursor_key='k' * 64)
        with self.assertRaises(Exception):
            mod.search_sources('north', mod.validate_query({'q': 'other', 'limit': 10, 'cursor': page1['next_cursor']}),
                               sources, principal_key='u:1', cursor_key='k' * 64)
        # Generation change -> restart advice (conflict)
        changed = {'decision': _source(items + [_doc('decision', 'north-d-999', 'Venue new', 'venue')])}
        with self.assertRaises(Exception) as restart:
            mod.search_sources('north', q2, changed, principal_key='u:1', cursor_key='k' * 64)
        self.assertIn('restart', str(restart.exception).lower())

        # Response page bounded to 64 KiB even when limit=50
        big_items = [_doc('decision', f'north-big-{i:03d}', 'Venue ' + 'T' * 200, 'venue ' + 'B' * 200)
                     for i in range(50)]
        with patch.object(mod, 'MAX_RESPONSE_BYTES', 4096):
            capped = mod.search_sources('north', mod.validate_query({'q': 'venue', 'limit': 50}),
                                        {'decision': _source(big_items)}, principal_key='u:1', cursor_key='k' * 64)
        self.assertLessEqual(len(json.dumps(capped, ensure_ascii=False).encode('utf-8')), 4096)
        self.assertGreater(len(capped['items']), 0)
        self.assertLess(len(capped['items']), 50)
        self.assertIsNotNone(capped['next_cursor'])


class LookupHttpTests(ServerHarness):
    """HTTP route POST /v1/projects/P/lookup, Phase A owner-facts contract, auth, CSRF, cold I/O races, and CLI."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.james, self.owner = self.person('james')
        self.pm, self.steward = self.person('pm')
        self.alex, self.coordinator = self.person('alex')
        self.dana, self.worker = self.person('dana')
        self.source = self.create_project(self.owner, 'Program')
        self.area = self.create_project(self.coordinator, 'Research')
        self.member(self.source, self.pm, 'coordinator', self.owner)
        self.member(self.area, self.dana, 'contributor', self.coordinator)
        self.member(self.source, self.dana, 'viewer', self.owner)

        # Provision PM as steward for James on Program and publish one current + one superseded + one withdrawn + one draft
        self.expect(200, self.request('PUT', '/v1/admin/owner-stewards', {
            'project_id': self.source, 'subject_id': self.james,
            'steward_id': self.pm, 'enabled': True,
        }, token=self.admin))
        self.visible_link = {'project_id': self.area, 'task_id': self.area + '-1'}
        self.hidden_link = {'project_id': self.source, 'task_id': self.source + '-9'}

        d1 = self.expect(201, self.request('POST', f'/v1/projects/{self.source}/owner-facts', {
            'subject_id': self.james, 'type': 'decision', 'stated_on': '2026-12-03',
            'statement': 'Synthetic Tuesday venue briefing is mandatory.',
            'links': [self.visible_link, self.hidden_link],
        }, token=self.steward, key='lookup-of-cur'))
        self.fact_current = self.expect(200, self.request(
            'POST', f"/v1/projects/{self.source}/owner-facts/{d1['id']}/publish",
            {'expected_revision': d1['revision'], 'safety_confirmed': True},
            token=self.steward, key='lookup-of-cur-pub'))

        # Draft only (must NEVER appear in lookup)
        self.fact_draft = self.expect(201, self.request('POST', f'/v1/projects/{self.source}/owner-facts', {
            'subject_id': self.james, 'type': 'fact', 'stated_on': '2026-12-04',
            'statement': 'Private unpublished venue draft canary.',
        }, token=self.steward, key='lookup-of-draft'))

        # Withdrawn published fact (must NEVER show old text; tombstone ONLY on history=True)
        d_w = self.expect(201, self.request('POST', f'/v1/projects/{self.source}/owner-facts', {
            'subject_id': self.james, 'type': 'fact', 'stated_on': '2026-12-02',
            'statement': 'Retracted legacy venue remark canary.',
        }, token=self.steward, key='lookup-of-wd'))
        pub_w = self.expect(200, self.request(
            'POST', f"/v1/projects/{self.source}/owner-facts/{d_w['id']}/publish",
            {'expected_revision': d_w['revision'], 'safety_confirmed': True},
            token=self.steward, key='lookup-of-wd-pub'))
        self.fact_withdrawn = self.expect(200, self.request(
            'POST', f"/v1/projects/{self.source}/owner-facts/{pub_w['id']}/withdraw",
            {'expected_revision': pub_w['revision'], 'reason': 'Withdrawn synthetic remark.'},
            token=self.steward, key='lookup-of-wd-go'))

        # Configure synthetic decision/requirement sources on the in-process backend
        self.native_calls = []
        self.native_hook = None
        self.project_sources = {
            self.area: {
                'decision': _source([
                    _doc('decision', f'{self.area}-dec-1', 'Tuesday venue briefing decision',
                         'Confirmed synthetic Tuesday venue cadence.',
                         status='open', authority='counts', current=True, date='2026-12-04T03:00:00Z'),
                ]),
                'requirement': _source([
                    _doc('requirement', f'{self.area}-req-1', 'Venue schedule requirement',
                         'Publish the synthetic venue timetable.',
                         status='accepted', authority='validated-acceptance', current=True,
                         date='2026-12-03T10:00:00Z', date_source='acceptance', key='REQ-VENUE', revision=1,
                         record_kind='requirement'),
                ]),
            },
            self.source: {
                'decision': _source([
                    _doc('decision', f'{self.source}-dec-1', 'Program venue decision',
                         'Program-only venue policy.',
                         status='open', authority='counts', current=True, date='2026-12-04T04:00:00Z'),
                ]),
                'requirement': _source([]),
            },
        }
        self.backend.lookup_sources_provider = self._provide_sources

    def _provide_sources(self, project_id, principal, kinds):
        self.native_calls.append((project_id, tuple(kinds)))
        if self.native_hook is not None:
            hook = self.native_hook
            self.native_hook = None
            hook()
        by_project = self.project_sources.get(project_id, {})
        return {k: by_project.get(k, _source([])) for k in kinds}

    def person(self, name):
        password = name + '-lookup-pass'
        return self.create_account(self.admin, name, password), self.login(name, password)[0]

    def member(self, project, person, role, token):
        self.expect(200, self.request('PUT', f'/v1/projects/{project}/members/{person}',
                                      {'role': role}, token=token))

    def expect(self, status, response):
        self.assertEqual(status, response.status, response.data)
        return response.data

    def lookup(self, project, body, *, token=None, headers=None):
        return self.request('POST', f'/v1/projects/{project}/lookup', body, token=token, headers=headers)

    def issue_credential(self, token, project, **body):
        response = self.request('POST', f'/v1/projects/{project}/worker-credentials',
                                body or {'label': 'worker'}, token=token)
        self.assertEqual(201, response.status, response.data)
        return response.data['credential']

    def test_coordinator_searches_all_three_sources_and_redacts_unreadable_links(self):
        # Alex coordinates Research (area) ONLY; has NO access to Program (source)
        res = self.expect(200, self.lookup(self.area, {'q': 'venue'}, token=self.coordinator))
        self.assertEqual('lookup-v1', res['schema'])
        self.assertEqual(self.area, res['project'])
        self.assertEqual({'decision', 'requirement', 'owner-statement'}, set(res['sources']))
        self.assertEqual({'decision', 'requirement', 'owner-statement'}, {h['kind'] for h in res['items']})
        self.assertEqual('complete', res['coverage'])
        # Draft and withdrawn old text NEVER leak
        serialized = json.dumps(res)
        self.assertNotIn('Private unpublished venue draft canary', serialized)
        self.assertNotIn('Retracted legacy venue remark canary', serialized)
        self.assertNotIn(self.source + '-9', serialized)
        # Owner statement carries only independently readable link (area-1)
        of_hit = next(h for h in res['items'] if h['kind'] == 'owner-statement')
        self.assertEqual(self.fact_current['id'], of_hit['id'])
        self.assertEqual([self.visible_link], of_hit['links'])
        # One native call for both decision and requirement
        self.assertEqual([(self.area, ('decision', 'requirement'))], self.native_calls)

    def test_owner_facts_only_query_makes_zero_native_calls_and_handles_tombstone_history(self):
        res = self.expect(200, self.lookup(self.area, {
            'id': self.fact_withdrawn['id'], 'kinds': ['owner-statement'], 'history': False,
        }, token=self.coordinator))
        self.assertEqual([], self.native_calls)
        self.assertEqual([], res['items'])
        hist = self.expect(200, self.lookup(self.area, {
            'id': self.fact_withdrawn['id'], 'kinds': ['owner-statement'], 'history': True,
        }, token=self.coordinator))
        self.assertEqual([], self.native_calls)
        self.assertEqual(1, len(hist['items']))
        tomb = hist['items'][0]
        self.assertEqual('withdrawn', tomb['status'])
        self.assertFalse(tomb['current'])
        self.assertEqual('', tomb['line'])
        self.assertNotIn('Retracted legacy venue remark canary', json.dumps(hist))

    def test_mixed_authorization_omits_owner_facts_completely_for_worker_lane(self):
        # Dana is contributor on area (CAP_READ only, no CAP_COORDINATE)
        res = self.expect(200, self.lookup(self.area, {'q': 'venue'}, token=self.worker))
        self.assertEqual({'decision', 'requirement'}, set(res['sources']))
        self.assertNotIn('owner-statement', res['sources'])
        self.assertNotIn('owner-statement', json.dumps(res))
        self.assertNotIn(self.fact_current['id'], json.dumps(res))
        # Requesting ONLY owner-statement is refused 403
        self.expect(403, self.lookup(self.area, {'q': 'venue', 'kinds': ['owner-statement']}, token=self.worker))
        # Worker credential (CAP_READ) behaves identically
        wcred = self.issue_credential(self.coordinator, self.area, label='worker', scopes=['read', 'tasks'])['secret']
        res_cred = self.expect(200, self.lookup(self.area, {'q': 'venue'}, token=wcred))
        self.assertEqual({'decision', 'requirement'}, set(res_cred['sources']))
        self.expect(403, self.lookup(self.area, {'q': 'venue', 'kinds': ['owner-statement']}, token=wcred))

    def test_distinct_project_scopes_and_no_cross_project_leakage(self):
        # Dana is member of both area (contributor) and source (viewer)
        r_area = self.expect(200, self.lookup(self.area, {'q': 'venue'}, token=self.worker))
        r_src = self.expect(200, self.lookup(self.source, {'q': 'venue'}, token=self.worker))
        self.assertNotIn(f'{self.source}-dec-1', json.dumps(r_area))
        self.assertNotIn(f'{self.area}-dec-1', json.dumps(r_src))
        # Non-member cannot search
        self.expect(404, self.lookup(self.source, {'q': 'venue'}, token=self.coordinator))

    def test_live_recheck_after_native_read_catches_demotion_removal_disable_and_archival(self):
        # 1. Demotion from coordinator -> contributor during cold native I/O drops owner-statement cleanly
        def demote():
            self.service.state['memberships'][self.area][self.alex] = 'contributor'
            self.service.store.save()
        self.native_hook = demote
        res = self.expect(200, self.lookup(self.area, {'q': 'venue'}, token=self.coordinator))
        self.assertEqual({'decision', 'requirement'}, set(res['sources']))
        self.assertNotIn(self.fact_current['id'], json.dumps(res))

        # Restore role, then test membership removal during native I/O -> 404/403
        self.service.state['memberships'][self.area][self.alex] = 'coordinator'
        self.service.store.save()
        def remove():
            self.service.state['memberships'][self.area].pop(self.alex, None)
            self.service.store.save()
        self.native_hook = remove
        dropped = self.lookup(self.area, {'q': 'venue'}, token=self.coordinator)
        self.assertIn(dropped.status, (403, 404))
        self.assertNotIn(f'{self.area}-dec-1', json.dumps(dropped.data))

        # Restore, then test user disable during native I/O -> 401/403
        self.service.state['memberships'][self.area][self.alex] = 'coordinator'
        self.service.store.save()
        def disable():
            self.service.state['users'][self.alex]['disabled'] = True
            self.service.store.save()
        self.native_hook = disable
        disabled = self.lookup(self.area, {'q': 'venue'}, token=self.coordinator)
        self.assertIn(disabled.status, (401, 403))

        # Restore, then test project archival during native I/O -> 404
        self.service.state['users'][self.alex]['disabled'] = False
        self.service.store.save()
        def archive():
            self.service.state['projects'][self.area]['archived'] = True
            self.service.store.save()
        self.native_hook = archive
        archived = self.lookup(self.area, {'q': 'venue'}, token=self.coordinator)
        self.assertIn(archived.status, (403, 404))

    def test_unavailable_owner_ledger_reports_unavailable_never_fake_empty(self):
        with patch.object(owner_ledger, 'transaction', side_effect=owner_ledger.unavailable()):
            res = self.expect(200, self.lookup(self.area, {'q': 'venue'}, token=self.coordinator))
        self.assertEqual('unavailable', res['sources']['owner-statement']['status'])
        self.assertEqual('partial', res['coverage'])
        self.assertEqual('complete', res['sources']['decision']['status'])

    def test_csrf_enforced_for_cookie_post_and_raw_query_kept_out_of_audit_and_errors(self):
        canary = 'confidential-lookup-probe-999'
        # Cookie POST without CSRF token is refused 403
        sess = self.request('POST', '/v1/sessions', {'username': 'alex', 'password': 'alex-lookup-pass'})
        self.assertEqual(201, sess.status, sess.data)
        cookie = sess.set_cookies()[0].split(';')[0]
        csrf = sess.data['session']['csrf_token']
        no_csrf = self.request('POST', f'/v1/projects/{self.area}/lookup', {'q': canary}, cookie=cookie)
        self.assertEqual(403, no_csrf.status)
        with_csrf = self.request('POST', f'/v1/projects/{self.area}/lookup', {'q': canary},
                                 cookie=cookie, csrf=csrf)
        self.assertEqual(200, with_csrf.status, with_csrf.data)
        # Raw query text must NEVER appear in audit log or error replies
        self.assertNotIn(canary, json.dumps(self.service.state.get('audit', [])))
        bad = self.lookup(self.area, {'q': canary, 'limit': 999}, token=self.coordinator)
        self.assertEqual(422, bad.status)
        self.assertNotIn(canary, json.dumps(bad.data))

    def test_http_client_lookup_file_and_stdin_and_agent_md_example(self):
        # 1. http_client.py lookup --file and --stdin
        with TemporaryDirectory(dir=os.environ.get('TMPDIR')) as td:
            qfile = Path(td) / 'query.json'
            qfile.write_text(json.dumps({'q': 'venue', 'limit': 5}), encoding='utf-8')
            base_url = f'http://127.0.0.1:{self.port}'
            stdout = io.StringIO()
            with patch.dict(os.environ, {'ORCHESTRA_HTTP_TOKEN': self.coordinator}), \
                    patch.object(sys, 'stdout', stdout):
                rc = http_client.main(['--base-url', base_url, '--token=' + self.coordinator,
                                       'lookup', self.area, '--file', str(qfile)])
            self.assertEqual(0, rc)
            parsed = json.loads(stdout.getvalue())
            self.assertEqual('lookup-v1', parsed['schema'])
            self.assertGreaterEqual(len(parsed['items']), 1)

            # --stdin keeps query text out of argv
            stdout2 = io.StringIO()
            with patch.object(sys, 'stdin', io.StringIO(json.dumps({'q': 'venue'}))), \
                    patch.object(sys, 'stdout', stdout2):
                rc2 = http_client.main(['--base-url', base_url, '--token=' + self.coordinator,
                                        'lookup', self.area, '--stdin'])
            self.assertEqual(0, rc2)
            self.assertEqual('lookup-v1', json.loads(stdout2.getvalue())['schema'])

        # 2. Worked example body exported by web/js/agentSetup.js runs against the real route
        node = shutil.which('node')
        if node:
            out = run_node_module(self, node,
                                  "const m = await import(process.argv[1]); console.log(m.LOOKUP_EXAMPLE_BODY);",
                                  SETUP_JS.as_uri())
            self.assertEqual(0, out.returncode, out.stderr)
            example_body = json.loads(out.stdout.strip())
            example_res = self.expect(200, self.lookup(self.area, example_body, token=self.coordinator))
            self.assertEqual('lookup-v1', example_res['schema'])

    def test_http_client_lookup_accepts_dash_leading_token_with_equals_form(self):
        # kittrial-5bb.713: secrets.token_urlsafe(32) starts with '-' 1 in 64 times;
        # the '--token=' + token form must succeed end-to-end for lookup --file and --stdin.
        import http_auth
        fixed_token = '-dash-lookup-token-' + 'a' * 24
        fixed_csrf = 'dash-lookup-csrf-' + 'b' * 26
        with patch.object(http_auth, 'new_token', side_effect=[fixed_token, fixed_csrf]):
            dash_token = self.login('alex', 'alex-lookup-pass')[0]
        self.assertEqual(fixed_token, dash_token)
        self.assertTrue(dash_token.startswith('-'))

        with TemporaryDirectory(dir=os.environ.get('TMPDIR')) as td:
            qfile = Path(td) / 'query.json'
            qfile.write_text(json.dumps({'q': 'venue', 'limit': 5}), encoding='utf-8')
            base_url = f'http://127.0.0.1:{self.port}'

            stdout = io.StringIO()
            with patch.object(sys, 'stdout', stdout):
                rc = http_client.main(['--base-url', base_url, '--token=' + dash_token,
                                       'lookup', self.area, '--file', str(qfile)])
            self.assertEqual(0, rc)
            parsed = json.loads(stdout.getvalue())
            self.assertEqual('lookup-v1', parsed['schema'])
            self.assertGreaterEqual(len(parsed['items']), 1)

            stdout2 = io.StringIO()
            with patch.object(sys, 'stdin', io.StringIO(json.dumps({'q': 'venue'}))), \
                    patch.object(sys, 'stdout', stdout2):
                rc2 = http_client.main(['--base-url', base_url, '--token=' + dash_token,
                                        'lookup', self.area, '--stdin'])
            self.assertEqual(0, rc2)
            parsed2 = json.loads(stdout2.getvalue())
            self.assertEqual('lookup-v1', parsed2['schema'])
            self.assertGreaterEqual(len(parsed2['items']), 1)

    def test_task_brief_carries_compact_lookup_hint_without_answer_text(self):
        created = self.expect(201, self.create_task(self.coordinator, self.area, 'Brief hint fixture'))
        task_id = created['task']['id'] if 'task' in created else created['id']
        # S6: default unflagged GET /brief must NOT carry the lookup key (preserves default body & fingerprints).
        b_default = self.expect(200, self.request('GET', f'/v1/projects/{self.area}/tasks/{task_id}/brief',
                                                  token=self.coordinator))
        self.assertNotIn('lookup', b_default)

        b_coord = self.expect(200, self.request(
            'GET', f'/v1/projects/{self.area}/tasks/{task_id}/brief?include_lookup_hint=1',
            token=self.coordinator))
        self.assertIn('lookup', b_coord)
        self.assertEqual(b_default['activity_cursor'], b_coord['activity_cursor'])
        self.assertEqual(f'/v1/projects/{self.area}/lookup', b_coord['lookup']['route'])
        self.assertEqual(self.area, b_coord['lookup']['project'])
        self.assertTrue(b_coord['lookup']['owner_facts_available'])
        self.assertNotIn('Synthetic Tuesday venue briefing', json.dumps(b_coord['lookup']))

        b_worker = self.expect(200, self.request(
            'GET', f'/v1/projects/{self.area}/tasks/{task_id}/brief?include_lookup_hint=1',
            token=self.worker))
        self.assertFalse(b_worker['lookup']['owner_facts_available'])
        self.assertEqual(['decision', 'requirement'], b_worker['lookup']['sources'])

        # Reject bogus include_lookup_hint value
        bad = self.request('GET', f'/v1/projects/{self.area}/tasks/{task_id}/brief?include_lookup_hint=maybe',
                           token=self.coordinator)
        self.assertEqual(422, bad.status)

    def test_inprocess_backend_without_provider_reports_unavailable_not_complete_empty(self):
        # S4: in-process backend without a lookup_sources_provider must return unavailable, never complete empty.
        self.backend.lookup_sources_provider = None
        res = self.expect(200, self.lookup(self.area, {'q': 'venue', 'kinds': ['decision', 'requirement']},
                                           token=self.coordinator))
        self.assertEqual('unavailable', res['coverage'])
        self.assertEqual('unavailable', res['sources']['decision']['status'])
        self.assertEqual('unavailable', res['sources']['requirement']['status'])
        self.assertIn('snapshot-unavailable', res['sources']['decision']['issues'])
        self.assertIn('snapshot-unavailable', res['sources']['requirement']['issues'])
        self.assertEqual([], res['items'])

    def test_owner_facts_lookup_reader_caps_audience_and_local_install_only(self):
        # S5 & Q1: pin named lookup reader constants (row, byte, wall-time caps), audience/draft rules, and local-only path.
        import owner_facts
        self.assertEqual(20000, owner_ledger.MAX_LOOKUP_ROWS)
        self.assertGreater(owner_ledger.MAX_LOOKUP_BYTES, 0)
        self.assertGreater(owner_ledger.MAX_LOOKUP_SECONDS, 0)

        # Seed 3 current statements + 1 draft in the local ledger
        for i in range(3):
            with self.service.store.lock, owner_ledger.transaction(self.service.store, write=True) as db:
                owner_ledger.insert(db, (self.source, self.james), {
                    'type': 'fact', 'stated_on': f'2026-12-0{i + 1}',
                    'statement': f'Cap test statement {i} ' + ('z' * 80),
                    'links': [{'project_id': self.area, 'task_id': f'{self.area}-1'},
                              {'project_id': self.source, 'task_id': f'{self.source}-9'}],
                }, (self.pm, 'pm'), f'2026-12-0{i + 1}T00:00:00Z', status='current')
        with self.service.store.lock, owner_ledger.transaction(self.service.store, write=True) as db:
            owner_ledger.insert(db, (self.source, self.james), {
                'type': 'fact', 'stated_on': '2026-12-05',
                'statement': 'Secret unpublished draft cap fixture.',
                'links': [],
            }, (self.pm, 'pm'), '2026-12-05T00:00:00Z', status='draft')

        coord_principal = self.service.authenticate(self.coordinator)
        reader = owner_facts.OwnerFacts(self.service)

        # Row cap -> partial with owner-row-limit, drafts excluded, foreign links redacted
        r_row = reader.lookup_read(coord_principal, self.area, history=True, max_rows=2)
        self.assertEqual('partial', r_row['status'])
        self.assertIn('owner-row-limit', r_row['issues'])
        self.assertEqual(2, len(r_row['items']))
        self.assertNotIn('Secret unpublished draft', json.dumps(r_row))
        self.assertNotIn(self.source + '-9', json.dumps(r_row))

        # Byte cap -> partial with owner-byte-limit
        r_byte = reader.lookup_read(coord_principal, self.area, history=True, max_bytes=350)
        self.assertEqual('partial', r_byte['status'])
        self.assertIn('owner-byte-limit', r_byte['issues'])
        self.assertLess(len(r_byte['items']), 4)

        # Wall-time cap -> partial with owner-time-limit
        ticks = iter([0.0, 0.1, 100.0, 200.0])
        r_time = reader.lookup_read(coord_principal, self.area, history=True, max_seconds=1.0,
                                    monotonic=lambda: next(ticks, 200.0))
        self.assertEqual('partial', r_time['status'])
        self.assertIn('owner-time-limit', r_time['issues'])

        # Audience rule: viewer (self.worker on self.source) cannot call lookup_read
        viewer_principal = self.service.authenticate(self.worker)
        with self.assertRaises(http_service.HttpError) as err:
            reader.lookup_read(viewer_principal, self.source)
        self.assertEqual(403, err.exception.status)

        # Q1: owner-facts lookup refuses a sidecar symlink pointing outside the install root
        outside = TemporaryDirectory(prefix='other-install-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(outside.cleanup)
        foreign_db = Path(outside.name) / 'other-install.sqlite3'
        sidecar = Path(self.service.store.records.path)
        shutil.copy2(str(sidecar), str(foreign_db))
        backup_sidecar = sidecar.with_suffix('.bak')
        shutil.move(str(sidecar), str(backup_sidecar))
        try:
            os.symlink(str(foreign_db), str(sidecar))
            with self.assertRaises(http_service.HttpError) as sym_err:
                reader.lookup_read(coord_principal, self.area)
            self.assertEqual(503, sym_err.exception.status)
        finally:
            if sidecar.is_symlink():
                sidecar.unlink()
            shutil.move(str(backup_sidecar), str(sidecar))

        # S5 & Q1 docs pin in docs/OWNER_FACTS.md
        doc = (KIT / 'docs' / 'OWNER_FACTS.md').read_text(encoding='utf-8')
        self.assertIn('50 records and 64 KiB', doc)
        self.assertIn('MAX_LOOKUP_ROWS', doc)
        self.assertIn('MAX_LOOKUP_BYTES', doc)
        self.assertIn('MAX_LOOKUP_SECONDS', doc)
        self.assertIn('local-install-only', doc.lower())

    def test_owner_statements_viewer_and_expired_credential_cases(self):
        # N1: viewer (dana/self.worker on self.source) gets decision+requirement only (403 on explicit owner-statement);
        # expired coordinator credential -> 401 with zero owner-statement leak.
        res_viewer = self.expect(200, self.lookup(self.source, {'q': 'venue'}, token=self.worker))
        self.assertEqual({'decision', 'requirement'}, set(res_viewer['sources']))
        self.assertNotIn('Synthetic Tuesday venue briefing', json.dumps(res_viewer))
        denied_viewer = self.lookup(self.source, {'q': 'venue', 'kinds': ['owner-statement']}, token=self.worker)
        self.assertEqual(403, denied_viewer.status)

        # Expired coordinator credential -> 401, zero owner-statement leak
        issued = self.issue_credential(self.coordinator, self.area, label='expiring-coord', scopes=['read', 'tasks'])
        cred_token = issued['secret']
        cred_id = issued['id']
        with self.service.store.lock:
            self.service.state['credentials'][cred_id]['expires_at'] = 1.0
            self.service.store.save()
        expired = self.lookup(self.area, {'q': 'venue', 'kinds': ['owner-statement']}, token=cred_token)
        self.assertEqual(401, expired.status)
        self.assertNotIn('Synthetic Tuesday venue briefing', json.dumps(expired.data))

    def test_served_guidance_carries_exact_lookup_guidance_line(self):
        # Q2: GET /v1/projects/P/guidance serves the exact single-line LOOKUP_GUIDANCE_LINE without altering text/version.
        import lookup as lookup_mod
        self.assertTrue(hasattr(lookup_mod, 'LOOKUP_GUIDANCE_LINE'))
        self.assertNotIn('\n', lookup_mod.LOOKUP_GUIDANCE_LINE)
        stub_result = {
            'schema_version': 1, 'present': True, 'version': 'a' * 64,
            'set_at': '2026-12-07T00:00:00Z', 'set_by': 'ops', 'set_via': 'host',
            'text': 'Standing project note.', 'changed': False, 'since': None,
            'since_known': True, 'previous_version': None, 'previous_text': None,
            'acknowledged': False, 'attention': True, 'unreadable': False,
        }
        self.backend.guidance_command = lambda principal, pid, op, **kw: dict(stub_result)
        got = self.expect(200, self.request('GET', f'/v1/projects/{self.area}/guidance', token=self.coordinator))
        self.assertEqual(lookup_mod.LOOKUP_GUIDANCE_LINE, got.get('lookup_guidance'))
        self.assertEqual('Standing project note.', got['text'])
        self.assertEqual('a' * 64, got['version'])

        # Same exact line in templates/*.md and AGENT.md v5
        worker_prompt = (KIT / 'templates/WORKER_PROMPT.md').read_text(encoding='utf-8')
        coord_prompt = (KIT / 'templates/COORDINATOR_PROMPT.md').read_text(encoding='utf-8')
        self.assertIn(lookup_mod.LOOKUP_GUIDANCE_LINE, worker_prompt)
        self.assertIn(lookup_mod.LOOKUP_GUIDANCE_LINE, coord_prompt)
        node = shutil.which('node')
        if node:
            script = (
                "const m = await import(process.argv[1]);"
                "console.log(m.agentGuide(m.secretlessPayload({agent:{id:'a1',name:'w',owner_display_name:'O',projects:['alpha'],coordinates:[]},setup:{}}, 'https://office.example:7443')));"
            )
            out = run_node_module(self, node, script, SETUP_JS.as_uri())
            self.assertEqual(0, out.returncode, out.stderr)
            self.assertIn(lookup_mod.LOOKUP_GUIDANCE_LINE, out.stdout)


@unittest.skipUnless(endpoint is not None and os.name == 'posix' and hasattr(socket, 'AF_UNIX'),
                     'Private host adapter requires fcntl and Unix sockets')
class ConfinedHostLookupTests(unittest.TestCase):
    """Confined CLI client.py lookup -> endpoint.py -> host_notes.py enrollment and parity."""

    def setUp(self):
        scratch = TemporaryDirectory(prefix='lookup-host-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / 'deployment.private.json').write_text('{"operators":["operator"]}')
        for project in ('north', 'south'):
            path = self.root / 'projects' / project
            (path / '.beads').mkdir(parents=True)
            (path / '.beads' / 'metadata.json').write_text('{}')
            (path / '.sessions.json').write_text(json.dumps(dict(
                schema_version=1, records={}, owners={'worker-' + project: 'lane:' + project})))
        self.service = Service(Store(self.root / 'state.json'))
        self.service.state['projects']['north'] = {'id': 'north', 'archived': False}
        self.service.store.save()
        # Enroll notes ONLY initially — must NOT authorize lookup!
        self.enroll(scope='notes')
        # Seed one current owner statement
        with self.service.store.lock, owner_ledger.transaction(self.service.store, write=True, initialize=True) as db:
            owner_ledger.insert(db, ('north', 'fixture-subject'), {
                'type': 'fact', 'stated_on': '2026-12-03',
                'statement': 'Confined host lookup venue rule.',
                'links': [{'project_id': 'north', 'task_id': 'north-1'},
                          {'project_id': 'south', 'task_id': 'south-1'}],
            }, ('fixture-recorder', 'Fixture recorder'), '2026-12-03T00:00:00Z', status='current')
        self.running = host_notes.start(self.root, self.service, lambda *_: False)
        self.addCleanup(self.running.close)
        # Inject controlled native lookup source on the manager
        self.service.host_notes_manager.lookup_sources_provider = lambda project, actor, kinds: {
            k: _source([_doc('decision', f'{project}-dec-host', 'Host venue decision', 'Host venue body')]
                       if k == 'decision' else [])
            for k in kinds
        }

    def enroll(self, *, scope='lookup', revoke=False):
        return host_notes.enroll(self.root, 'north', 'lane:north', 'operator',
                                 approved_by='person:owner', approval='decision:reviewed',
                                 scope=scope, revoke=revoke)

    def call_endpoint(self, args, *, attachments=None, project='north', actor='worker-north',
                      principal='lane:north', scope=('north',), **extra):
        req = {'project': project, 'actor': actor, 'action': 'lookup', 'args': list(args),
               'attachments': attachments or {}, **extra}
        return endpoint.execute(self.root, req, key_projects=scope, key_principal=principal)

    def test_lookup_requires_independent_enrollment_and_respects_owner_facts_scope(self):
        # Notes grant alone does NOT authorize lookup
        att = {'0': {'flag': '--file', 'text': json.dumps({'q': 'venue'})}}
        denied = self.call_endpoint(['--file', '@attachment:0'], attachments=att)
        self.assertEqual(403, denied.get('lookup_status'))

        # Enroll lookup ONLY (without owner-facts): decision+requirement returned, owner-statement omitted
        self.enroll(scope='lookup')
        res1 = self.call_endpoint(['--file', '@attachment:0'], attachments=att)
        self.assertEqual(0, res1['returncode'], res1['stderr'])
        body1 = json.loads(res1['stdout'])
        self.assertEqual({'decision', 'requirement'}, set(body1['sources']))
        self.assertNotIn('owner-statement', json.dumps(body1))
        # Explicitly asking ONLY for owner-statement without owner-facts enrollment -> 403
        att_of = {'0': {'flag': '--file', 'text': json.dumps({'q': 'venue', 'kinds': ['owner-statement']})}}
        self.assertEqual(403, self.call_endpoint(['--file', '@attachment:0'], attachments=att_of).get('lookup_status'))

        # Enroll owner-facts too -> all 3 sources available, foreign links filtered to north only
        self.enroll(scope='owner-facts')
        res2 = self.call_endpoint(['--file', '@attachment:0'], attachments=att)
        self.assertEqual(0, res2['returncode'], res2['stderr'])
        body2 = json.loads(res2['stdout'])
        self.assertEqual({'decision', 'requirement', 'owner-statement'}, set(body2['sources']))
        of_hit = next(h for h in body2['items'] if h['kind'] == 'owner-statement')
        self.assertEqual([{'project_id': 'north', 'task_id': 'north-1'}], of_hit['links'])
        self.assertNotIn('south-1', json.dumps(body2))

        # Missing principal or project scope -> 403; bound principal acting as unowned actor -> ValueError gate
        for bad_kw in (dict(principal=None), dict(scope=None)):
            self.assertEqual(403, self.call_endpoint(['--file', '@attachment:0'], attachments=att, **bad_kw).get('lookup_status'))
        for bad_kw in (dict(actor='worker-south'), dict(principal='lane:south')):
            with self.assertRaises(ValueError) as caught:
                self.call_endpoint(['--file', '@attachment:0'], attachments=att, **bad_kw)
            self.assertIn('bound to principal', str(caught.exception))
        self.assertEqual(422, self.call_endpoint(['--file', '@attachment:0'], attachments=att, extra_key=1).get('lookup_status'))

        # Revoke lookup enrollment -> refused
        self.enroll(scope='lookup', revoke=True)
        self.assertEqual(403, self.call_endpoint(['--file', '@attachment:0'], attachments=att).get('lookup_status'))

    def test_client_lookup_accepts_stdin_without_shell_arg_query_text(self):
        self.assertIn('lookup', client.contributor_command_names())
        with patch.object(sys, 'stdin', io.StringIO(json.dumps({'q': 'venue'}))):
            wire = json.loads(client._wire('north', 'worker-north', ['--stdin'], 'lookup', None))
        self.assertEqual('lookup', wire['action'])
        self.assertTrue(any(v.get('flag') == '--file' and 'venue' in v.get('text', '')
                            for v in wire.get('attachments', {}).values()))
        self.assertNotIn('venue', ' '.join(wire['args']))


class GuidanceAndFingerprintTests(unittest.TestCase):
    """Guidance updates across WORKER_PROMPT, COORDINATOR_PROMPT, AGENT.md (v5) and unflagged brief preservation."""

    def test_prompts_and_agent_md_instruct_search_before_asking(self):
        worker_prompt = (KIT / 'templates/WORKER_PROMPT.md').read_text(encoding='utf-8')
        coord_prompt = (KIT / 'templates/COORDINATOR_PROMPT.md').read_text(encoding='utf-8')
        self.assertIn('lookup', worker_prompt.lower())
        self.assertIn('before asking', worker_prompt.lower())
        self.assertIn('lookup', coord_prompt.lower())
        self.assertIn('before asking', coord_prompt.lower())
        self.assertEqual(6, http_service.ApiHandler.AGENT_MD_VERSION)

        node = shutil.which('node')
        if node:
            script = (
                "const m = await import(process.argv[1]);"
                "const w = m.agentGuide(m.secretlessPayload({agent:{id:'a1',name:'w',owner_display_name:'O',projects:['alpha'],coordinates:[]},setup:{}}, 'https://office.example:7443'));"
                "const c = m.agentGuide(m.secretlessPayload({agent:{id:'a2',name:'c',owner_display_name:'O',projects:['alpha'],coordinates:[{project:'alpha',effective:true}]},setup:{}}, 'https://office.example:7443'));"
                "console.log(JSON.stringify({version: m.AGENT_MD_VERSION_LINE, w, c}));"
            )
            out = run_node_module(self, node, script, SETUP_JS.as_uri())
            self.assertEqual(0, out.returncode, out.stderr)
            got = json.loads(out.stdout)
            self.assertTrue(got['version'].startswith('AGENT.md version 6 '))
            for text in (got['w'], got['c']):
                self.assertIn('/v1/projects/PROJECT/lookup', text)
                self.assertIn('before asking', text.lower())

    def test_unflagged_briefing_preserves_exact_fields_and_activity_cursor(self):
        rows = [{
            'id': 'alpha-1', 'title': 'Task one', 'description': 'Body', 'acceptance_criteria': 'Done',
            'status': 'open', 'issue_type': 'task', 'assignee': 'worker-1', 'labels': [],
            'dependencies': [], 'comments': [], 'created_at': '2026-12-03T00:00:00Z',
            'updated_at': '2026-12-03T00:00:00Z',
        }]
        plain = briefing.brief(rows, 'alpha', 'alpha-1')
        self.assertNotIn('lookup', plain)
        hinted = briefing.brief(rows, 'alpha', 'alpha-1', include_lookup_hint=True)
        self.assertEqual(plain['activity_cursor'], hinted['activity_cursor'])
        self.assertIn('lookup', hinted)
        self.assertEqual('/v1/projects/alpha/lookup', hinted['lookup']['route'])


class RepeatMetricsTests(unittest.TestCase):
    """Weekly repeated-question measurement: validation, idempotency, out-of-kit coverage, cohort comparison."""

    def mod(self):
        self.assertIsNotNone(importlib.util.find_spec('lookup_metrics'), 'lookup_metrics module not implemented yet')
        return importlib.import_module('lookup_metrics')

    def test_measurement_idempotency_validation_coverage_and_weekly_comparison(self):
        mod = self.mod()
        ledger = mod.RepeatMetricsLedger()
        # Reject excluded content / raw question / office codes in topic
        for bad_topic in ('office_code_1234', 'client-data-leak', 'http://example.org/x', 'Did James say yes?'):
            with self.assertRaises(ValueError):
                ledger.record_question(
                    request_id='req-bad', week='2026-W50', cohort='pilot', actor_role='coordinator',
                    topic=bad_topic, outcome='first-question', prior_lookup=True, recorded_at='2026-12-07T10:00:00Z')

        # repeated-already-answerable REQUIRES a current readable vetted record
        with self.assertRaises(ValueError):
            ledger.record_question(
                request_id='req-no-rec', week='2026-W50', cohort='pilot', actor_role='coordinator',
                topic='venue-schedule', outcome='repeated-already-answerable', prior_lookup=False,
                recorded_at='2026-12-07T10:00:00Z')
        with self.assertRaises(ValueError):
            ledger.record_question(
                request_id='req-stale-rec', week='2026-W50', cohort='pilot', actor_role='coordinator',
                topic='venue-schedule', outcome='repeated-already-answerable', prior_lookup=False,
                answer_record={'kind': 'decision', 'id': 'north-1', 'generation': 'a' * 64,
                               'current': False, 'readable_by_role': True},
                recorded_at='2026-12-07T10:00:00Z')

        vetted = {'kind': 'owner-statement', 'id': 'of-' + 'a' * 32, 'generation': 'public:1',
                  'current': True, 'readable_by_role': True}
        # Baseline week 2026-W50: 2 repeated (with 1 duplicate retry), 1 needed-clarification, 1 first-question
        ledger.record_question(
            request_id='w50-1', week='2026-W50', cohort='pilot', actor_role='coordinator',
            topic='venue-schedule', outcome='repeated-already-answerable', prior_lookup=False,
            answer_record=vetted, recorded_at='2026-12-07T10:00:00Z')
        # Exact retry with same request_id counted ONCE
        ledger.record_question(
            request_id='w50-1', week='2026-W50', cohort='pilot', actor_role='coordinator',
            topic='venue-schedule', outcome='repeated-already-answerable', prior_lookup=False,
            answer_record=vetted, recorded_at='2026-12-07T10:05:00Z')
        # Conflicting payload with same request_id refused
        with self.assertRaises(ValueError):
            ledger.record_question(
                request_id='w50-1', week='2026-W50', cohort='pilot', actor_role='coordinator',
                topic='other-topic', outcome='first-question', prior_lookup=False,
                recorded_at='2026-12-07T10:06:00Z')
        ledger.record_question(
            request_id='w50-2', week='2026-W50', cohort='pilot', actor_role='coordinator',
            topic='venue-schedule', outcome='repeated-already-answerable', prior_lookup=True,
            answer_record=vetted, recorded_at='2026-12-08T10:00:00Z')
        ledger.record_question(
            request_id='w50-3', week='2026-W50', cohort='pilot', actor_role='lane',
            topic='release-window', outcome='needed-clarification', prior_lookup=True,
            recorded_at='2026-12-09T10:00:00Z')
        ledger.record_question(
            request_id='w50-4', week='2026-W50', cohort='pilot', actor_role='lane',
            topic='new-scope', outcome='first-question', prior_lookup=False,
            recorded_at='2026-12-10T10:00:00Z')
        ledger.set_week_context(week='2026-W50', cohort='pilot', eligible_actors=4, complete_observation=True)
        ledger.record_out_of_kit(
            week='2026-W50', cohort='pilot',
            counts={'first-question': 1, 'repeated-already-answerable': 1, 'needed-clarification': 0, 'unknown': 0},
            coverage='partial', note='chat tally only')

        # Rollout week 2026-W51: 0 repeated, 2 needed-clarification, 2 first-question (all with prior_lookup)
        for i, outcome in enumerate(('first-question', 'first-question', 'needed-clarification', 'needed-clarification'), 1):
            ledger.record_question(
                request_id=f'w51-{i}', week='2026-W51', cohort='pilot', actor_role='coordinator',
                topic=f'topic-{i}', outcome=outcome, prior_lookup=True,
                recorded_at=f'2026-12-1{i}T10:00:00Z')
        ledger.set_week_context(week='2026-W51', cohort='pilot', eligible_actors=4, complete_observation=False,
                                incomplete_reason='one lane offline')

        w50 = ledger.weekly_report('2026-W50', cohort='pilot')
        self.assertEqual(4, w50['total_observed'])
        self.assertEqual(2, w50['repeated_already_answerable'])
        self.assertEqual(50.0, w50['repeats_per_100'])
        self.assertEqual(0.5, w50['prior_lookup_fraction'])
        self.assertEqual(4, w50['eligible_actors'])
        self.assertEqual(1, w50['out_of_kit']['counts']['repeated-already-answerable'])
        self.assertEqual('partial', w50['out_of_kit']['coverage'])

        comp = ledger.compare_weeks('2026-W50', ['2026-W51'], cohort='pilot')
        self.assertEqual(-2, comp['rollout'][0]['delta_repeated'])
        self.assertEqual(-50.0, comp['rollout'][0]['delta_repeats_per_100'])
        self.assertTrue(comp['incomplete_observation'])
        # Legitimate escalations (needed-clarification) NEVER count as repeats
        self.assertEqual(0, comp['rollout'][0]['report']['repeated_already_answerable'])
        self.assertEqual(2, comp['rollout'][0]['report']['outcomes']['needed-clarification'])

    # -- r2 additions: M1 durable CLI (restart, damaged file, concurrency), S1 M-B (3 draft layers), N4 --

    def test_m1_durable_cli_record_persists_across_restart_and_reports_week(self):
        mod = self.mod()
        scratch = TemporaryDirectory(prefix='lookup-metrics-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        proj = root / 'projects' / 'alpha'
        (proj / '.beads').mkdir(parents=True)
        (proj / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

        vetted = {'kind': 'owner-statement', 'id': 'of-' + 'b' * 32, 'generation': 'public:1',
                  'current': True, 'readable_by_role': True}
        rec1 = root / 'rec1.json'
        rec1.write_text(json.dumps({
            'request_id': 'cli-w50-1', 'week': '2026-W50', 'cohort': 'pilot', 'actor_role': 'coordinator',
            'topic': 'venue-schedule', 'outcome': 'repeated-already-answerable', 'prior_lookup': False,
            'answer_record': vetted, 'recorded_at': '2026-12-07T10:00:00Z',
        }), encoding='utf-8')
        rec2 = root / 'rec2.json'
        rec2.write_text(json.dumps({
            'request_id': 'cli-w50-2', 'week': '2026-W50', 'cohort': 'pilot', 'actor_role': 'lane',
            'topic': 'release-window', 'outcome': 'first-question', 'prior_lookup': True,
            'recorded_at': '2026-12-08T10:00:00Z',
        }), encoding='utf-8')

        # Record via lookup_metrics.py CLI in separate subprocesses (real restart boundary on POSIX and Windows!)
        for fpath in (rec1, rec2):
            p = subprocess.run(
                [sys.executable, str(KIT / 'lookup_metrics.py'),
                 'record', '--project-dir', str(proj), '--file', str(fpath)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(0, p.returncode, p.stderr + p.stdout)

        metrics_file = proj / mod.METRICS_FILENAME
        self.assertTrue(metrics_file.is_file())
        raw_doc = json.loads(metrics_file.read_text(encoding='utf-8'))
        self.assertEqual(mod.SCHEMA_VERSION, raw_doc['schema_version'])

        # Fresh subprocess report after restart (works on both POSIX and Windows)
        rep_direct = subprocess.run(
            [sys.executable, str(KIT / 'lookup_metrics.py'),
             'report', '--project-dir', str(proj), '--week', '2026-W50', '--cohort', 'pilot'],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(0, rep_direct.returncode, rep_direct.stderr + rep_direct.stdout)
        body = json.loads(rep_direct.stdout)
        self.assertEqual(2, body['total_observed'])
        self.assertEqual(1, body['repeated_already_answerable'])
        self.assertEqual(50.0, body['repeats_per_100'])
        self.assertEqual(0.5, body['prior_lookup_fraction'])

        # Verify full-body parity between admin.py report and lookup_metrics.py report BEFORE rec3
        # is recorded (subprocess on POSIX; admin.root_path requires a POSIX absolute path, so
        # Windows uses the same in-process root_path patch used by test_authority_changes / test_backup).
        def run_admin(*argv):
            if os.name == 'posix':
                proc = subprocess.run(
                    [sys.executable, str(KIT / 'admin.py'), '--root', str(root), *argv],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
                return proc.stdout
            import admin as admin_mod
            with patch.object(admin_mod, 'root_path', return_value=root), \
                    patch.object(sys, 'argv', ['admin.py', '--root', str(root), *argv]), \
                    patch('sys.stdout', new_callable=io.StringIO) as out_buf:
                admin_mod.main()
            return out_buf.getvalue()

        adm_before = json.loads(run_admin('lookup-metrics', 'report', 'alpha', '--week', '2026-W50', '--cohort', 'pilot'))
        self.assertEqual(body, adm_before)

        # Also verify admin.py lookup-metrics record + report end-to-end with a third record.
        rec3 = root / 'rec3.json'
        rec3.write_text(json.dumps({
            'request_id': 'cli-w50-3', 'week': '2026-W50', 'cohort': 'pilot', 'actor_role': 'lane',
            'topic': 'cadence-check', 'outcome': 'first-question', 'prior_lookup': True,
            'recorded_at': '2026-12-09T10:00:00Z',
        }), encoding='utf-8')
        run_admin('lookup-metrics', 'record', 'alpha', '--file', str(rec3))
        adm_body = json.loads(run_admin('lookup-metrics', 'report', 'alpha', '--week', '2026-W50', '--cohort', 'pilot'))
        self.assertEqual(3, adm_body['total_observed'])
        self.assertEqual(1, adm_body['repeated_already_answerable'])

    def test_m1_damaged_metrics_file_is_reported_and_never_silently_reset(self):
        mod = self.mod()
        scratch = TemporaryDirectory(prefix='lookup-metrics-dmg-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        proj = Path(scratch.name) / 'projects' / 'alpha'
        proj.mkdir(parents=True)
        metrics_file = proj / mod.METRICS_FILENAME

        for label, payload in (
            ('corrupt-json', b'{not valid json'),
            ('wrong-schema', b'{"schema_version": 99, "records": []}'),
            ('deeply-nested', b'{"schema_version": 1, "x": ' + b'[' * 200 + b']' * 200 + b'}'),
        ):
            with self.subTest(label=label):
                metrics_file.write_bytes(payload)
                with self.assertRaises(mod.MetricsDamagedError):
                    mod.report_durable(proj, '2026-W50', cohort='pilot')
                with self.assertRaises(mod.MetricsDamagedError):
                    mod.record_durable(
                        proj, request_id='r-after-dmg', week='2026-W50', cohort='pilot',
                        actor_role='coordinator', topic='venue-schedule', outcome='first-question',
                        prior_lookup=True, recorded_at='2026-12-07T10:00:00Z')
                # Damaged file is NEVER silently overwritten or reset!
                self.assertEqual(payload, metrics_file.read_bytes())

    def test_m1_concurrent_records_do_not_lose_entries(self):
        import threading
        mod = self.mod()
        scratch = TemporaryDirectory(prefix='lookup-metrics-conc-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        proj = Path(scratch.name) / 'projects' / 'alpha'
        proj.mkdir(parents=True)

        barrier = threading.Barrier(8)
        errors = []

        def worker(idx):
            try:
                barrier.wait(timeout=5.0)
                mod.record_durable(
                    proj, request_id=f'conc-{idx}', week='2026-W50', cohort='pilot',
                    actor_role='lane', topic=f'topic-{idx}', outcome='first-question',
                    prior_lookup=(idx % 2 == 0), recorded_at=f'2026-12-07T10:00:0{idx}Z')
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
        self.assertEqual([], errors)
        report = mod.report_durable(proj, '2026-W50', cohort='pilot')
        self.assertEqual(8, report['total_observed'])


class DraftExclusionLayerTests(unittest.TestCase):
    """S1 / M-B: verify each of the three owner-statement draft exclusions independently under history=true."""

    def test_m_b1_owner_ledger_lookup_rows_excludes_drafts_under_history(self):
        scratch = TemporaryDirectory(prefix='mb1-ledger-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        store = Store(Path(scratch.name) / 'state.json')
        with store.lock, owner_ledger.transaction(store, write=True, initialize=True) as db:
            cur = owner_ledger.insert(db, ('prog', 'acct-owner'), {
                'type': 'fact', 'stated_on': '2026-12-03', 'statement': 'Published venue rule.', 'links': [],
            }, ('acct-pm', 'pm'), '2026-12-03T00:00:00Z', status='current')
            draft = owner_ledger.insert(db, ('prog', 'acct-owner'), {
                'type': 'fact', 'stated_on': '2026-12-04', 'statement': 'Draft secret venue note.', 'links': [],
            }, ('acct-pm', 'pm'), '2026-12-04T00:00:00Z', status='draft')
            rows, _ = owner_ledger.lookup_rows(db, history=True)
        ids = [row['id'] for row in rows]
        self.assertIn(cur['id'], ids)
        self.assertNotIn(draft['id'], ids)

    def test_m_b2_owner_facts_to_source_excludes_drafts_under_history(self):
        import lookup as lookup_mod
        raw = {
            'status': 'complete', 'issues': [], 'generation': 'public:2',
            'items': [
                {'id': 'of-' + '1' * 32, 'status': 'current', 'type': 'fact', 'stated_on': '2026-12-03',
                 'statement': 'Published venue rule.', 'revision': 1, 'subject_id': 'acct-owner', 'links': []},
                {'id': 'of-' + '2' * 32, 'status': 'draft', 'type': 'fact', 'stated_on': '2026-12-04',
                 'statement': 'Draft secret venue note.', 'revision': 1, 'subject_id': 'acct-owner', 'links': []},
            ],
        }
        src = lookup_mod.owner_facts_to_source('prog', raw, history=True)
        self.assertEqual(['of-' + '1' * 32], [item['id'] for item in src['items']])
        self.assertNotIn('Draft secret venue note', json.dumps(src))

    def test_m_b3_search_sources_excludes_owner_drafts_under_history(self):
        import lookup as lookup_mod
        query = lookup_mod.validate_query({'q': 'venue', 'history': True, 'kinds': ['owner-statement']})
        sources = {
            'owner-statement': _source([
                _doc('owner-statement', 'of-' + '1' * 32, 'Owner fact', 'Published venue rule.',
                     status='current', authority='published-owner-statement', current=True),
                _doc('owner-statement', 'of-' + '2' * 32, 'Owner draft', 'Draft secret venue note.',
                     status='draft', authority='draft', current=False),
            ]),
        }
        res = lookup_mod.search_sources('prog', query, sources, principal_key='user:u1', cursor_key='k' * 32)
        self.assertEqual(['of-' + '1' * 32], [item['id'] for item in res['items']])
        self.assertNotIn('Draft secret venue note', json.dumps(res))


class HostLookupResilienceTests(unittest.TestCase):
    """N4: concurrent live state dict mutation during host decision reading must not crash lookup."""

    def test_n4_decision_source_catches_runtime_error_from_concurrent_mutation(self):
        import decision_attest
        import lookup_sources
        scratch = TemporaryDirectory(prefix='n4-host-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        proj = Path(scratch.name) / 'north'
        proj.mkdir()
        row = {
            'id': 'north-dec-1', 'title': 'Venue', 'description': 'Desc', 'status': 'open',
            'issue_type': 'decision', 'labels': ['decision'], 'comments': [],
            'created_at': '2026-12-03T00:00:00Z',
        }
        with patch.object(decision_attest, '_standing',
                          side_effect=RuntimeError('dictionary changed size during iteration')):
            res = lookup_sources.decision_source(proj, 'north', [row], {}, ['operator'], set())
        self.assertEqual('partial', res['status'])
        self.assertIn('unverifiable-decision', res['issues'])
        self.assertEqual([], res['items'])


@unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class LookupEndpointGateTests(unittest.TestCase):
    """r3 authorization gates: both `lookup` and `lookup-sources` are gated by key_projects and key_principal."""

    def setUp(self):
        scratch = TemporaryDirectory(prefix='lookup-gate-', dir=os.environ.get('TMPDIR'))
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        for project in ('alpha', 'beta'):
            path = self.root / 'projects' / project
            (path / '.beads').mkdir(parents=True)
            (path / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            (path / '.sessions.json').write_text(json.dumps({
                'schema_version': 1, 'records': {},
                'owners': {'actor-' + project: 'lane:' + project},
            }), encoding='utf-8')

    def test_lookup_is_refused_by_bound_key_principal_gate_before_host_notes(self):
        reached = AssertionError('lookup reached host_notes or subprocess past key_principal_refusal')
        for bad_actor in ('actor-beta', 'legacy-unowned', ''):
            with self.subTest(actor=bad_actor), \
                    patch.object(host_notes, 'authorize', side_effect=reached), \
                    patch.object(host_notes, 'call', side_effect=reached), \
                    patch.object(subprocess, 'run', side_effect=reached):
                req = {'project': 'alpha', 'actor': bad_actor, 'action': 'lookup',
                       'args': ['--q', 'venue'], 'attachments': {}}
                with self.assertRaises(ValueError) as caught:
                    endpoint.execute(self.root, req, key_projects=frozenset({'alpha'}), key_principal='lane:alpha')
                self.assertIn('bound to principal lane:alpha', str(caught.exception))

    def test_lookup_is_refused_by_bound_key_project_gate_before_project_read(self):
        reached = AssertionError('lookup reached project_dir or host_notes past key_project_refusal')
        with patch.object(endpoint, 'project_dir', side_effect=reached), \
                patch.object(host_notes, 'authorize', side_effect=reached), \
                patch.object(host_notes, 'call', side_effect=reached):
            for foreign in ('beta', 'gamma', '', None):
                with self.subTest(project=foreign), self.assertRaises(ValueError) as caught:
                    endpoint.execute(self.root, {'project': foreign, 'actor': 'actor-alpha',
                                                 'action': 'lookup', 'args': ['--q', 'venue']},
                                     key_projects=frozenset({'alpha'}))
                self.assertEqual('Unknown/uninitialized project', str(caught.exception))

    def test_lookup_sources_is_refused_structurally_for_bound_key_principal(self):
        reached = AssertionError('lookup-sources reached project_dir past SERVICE_ONLY_ACTIONS')
        with patch.object(endpoint, 'project_dir', side_effect=reached):
            with self.assertRaises(ValueError) as caught:
                endpoint.execute(self.root, {'project': 'alpha', 'actor': 'actor-alpha',
                                             'action': 'lookup-sources', 'args': ['decision']},
                                 key_principal='lane:alpha')
            self.assertEqual('lookup-sources is available only to the web service', str(caught.exception))

    def test_lookup_sources_is_refused_structurally_for_bound_key_project(self):
        reached = AssertionError('lookup-sources reached project_dir past key_project_refusal')
        with patch.object(endpoint, 'project_dir', side_effect=reached):
            for project in ('alpha', 'beta', 'Not A Name', None):
                with self.subTest(project=project), self.assertRaises(ValueError) as caught:
                    endpoint.execute(self.root, {'project': project, 'actor': 'actor-alpha',
                                                 'action': 'lookup-sources', 'args': ['decision']},
                                     key_projects=frozenset({'alpha'}))
                self.assertEqual('lookup-sources is available only to the web service', str(caught.exception))


def _only_its_own_tests(cls):
    """Borrow held.RealStackTests runtime without re-running inherited tests."""
    for base in (rb.RealBdLabelAliasTests, held.RealStackTests):
        for name in dir(base):
            if name.startswith('test_') and name not in cls.__dict__:
                setattr(cls, name, None)
    return cls


@unittest.skipIf(rb.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@_only_its_own_tests
class RealStackLookupComposedTests(held.RealStackTests):
    """kittrial-5bb.650.2 r4 (s2 / Opus N5): real composed path without stubbed providers.

    HTTP -> EndpointBackend.lookup_sources -> endpoint lookup-sources -> bd export --all -> lookup_sources.read.

    kittrial-5bb.650.2 r5: the skip is decided by the pin alone. The two base classes freeze their
    own skip flag when test_bd_label_aliases is imported (before this module may resolve the
    binary), and an inherited flag cannot be cleared by a decorator here. So this class sets its
    flag from PINNED_BD_BIN itself: unpinned it skips with the reason below; pinned it runs and
    setUpClass FAILS on any missing binary or native prerequisite.
    """

    __unittest_skip__ = not PINNED_BD_BIN
    __unittest_skip_why__ = 'requires pinned ORCHESTRA_BD_BIN'

    @classmethod
    def setUpClass(cls):
        # Strict: the pinned file must exist, and the fixture must have resolved exactly it (the
        # shared resolver falls back to a bd on PATH, which a pin must never silently use).
        if not Path(PINNED_BD_BIN).is_file():
            raise AssertionError('ORCHESTRA_BD_BIN=%r is pinned but is not a file' % PINNED_BD_BIN)
        if rb.BD is None or Path(rb.BD) != Path(PINNED_BD_BIN):
            raise AssertionError('ORCHESTRA_BD_BIN=%r is pinned but the native fixture resolved %r'
                                 % (PINNED_BD_BIN, str(rb.BD)))
        try:
            super().setUpClass()
        except unittest.SkipTest as skip:
            raise AssertionError('ORCHESTRA_BD_BIN is pinned, so the composed real-bd case must '
                                 'run; the native fixture did not provide it: %s' % skip) from skip

    def _bd_create(self, title, *, issue_type='task', labels='decision', description=''):
        proc = self.bd('create', title, '--type', issue_type, '--labels', labels,
                       '--description', description, '--json')
        self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
        created = json.loads(proc.stdout)
        row = created[0] if isinstance(created, list) else created
        return row['id']

    def test_http_lookup_real_bd_filters_record_anchor_and_not_work_rows(self):
        # 1. Ordinary decision (attested so it is current and appears in both default and history queries).
        ordinary_id = self._bd_create(
            'Ordinary composed venue decision',
            issue_type='task',
            labels='decision',
            description='Ordinary composed venue policy body.',
        )
        read_att = self.request('GET', f'/v1/projects/pp/decisions/{ordinary_id}/attestation',
                                token=self.tokens['alex'])
        self.assertEqual(200, read_att.status, read_att.data)
        attested = self.request('POST', f'/v1/projects/pp/decisions/{ordinary_id}/attest',
                                {'digest': read_att.data['digest']},
                                token=self.tokens['alex'], key='attest-composed-real-bd-1')
        self.assertEqual(201, attested.status, attested.data)

        # 2. Record-anchor decision (exact record label + matching reserved record comment).
        anchor_id = self._bd_create(
            'Anchor composed venue secret',
            issue_type='task',
            labels='decision,reference',
            description='Anchor composed venue canary body.',
        )
        added = self.bd('comments', 'add', anchor_id, 'Kind: reference-entry-v1\n{}')
        self.assertEqual(0, added.returncode, added.stderr + added.stdout)

        # 3. Not-work (event-typed) row carrying the decision label.
        event_id = self._bd_create(
            'Event composed venue secret',
            issue_type='event',
            labels='decision',
            description='Event composed venue canary body.',
        )

        # Query over real HTTP -> EndpointBackend -> endpoint.py lookup-sources -> real bd export --all.
        for history in (False, True):
            with self.subTest(history=history):
                resp = self.request('POST', '/v1/projects/pp/lookup',
                                    {'q': 'venue', 'kinds': ['decision'], 'history': history},
                                    token=self.tokens['alex'])
                self.assertEqual(200, resp.status, resp.data)
                body = resp.data
                self.assertEqual('complete', body['coverage'])
                self.assertEqual('complete', body['sources']['decision']['status'])
                hit_ids = [item['id'] for item in body['items']]
                self.assertIn(ordinary_id, hit_ids)
                self.assertNotIn(anchor_id, hit_ids)
                self.assertNotIn(event_id, hit_ids)
                raw = json.dumps(body)
                self.assertNotIn('Anchor composed venue', raw)
                self.assertNotIn('Event composed venue', raw)


if __name__ == '__main__':
    unittest.main()
