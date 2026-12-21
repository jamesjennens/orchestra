"""History reads (kittrial-5bb.529): newest-first and since=, whole comments with
canonical body + compatibility text alias (removed no earlier than 0.2.0) + body_bytes + body_sha256, single-entry
lookup (/history/entry) sharing the /history authorization gate, trim-safe in-process
entry IDs, and explicit old-server detection.

All rules are pinned with named tests and named negative controls across both
backends (EndpointBackend over strict_canonical_endpoint and InMemoryBackend),
plus a real-bd test class when ORCHESTRA_BD_BIN or bd is available.
"""
import hashlib
import http.server
import json
import socketserver
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import briefing  # noqa: E402
import http_client  # noqa: E402
import http_service  # noqa: E402
import test_bd_label_aliases as rb  # noqa: E402
import test_http_agents  # noqa: E402
import test_http_review_fixes as fixes  # noqa: E402


def only_own_tests(cls):
    """Borrow a harness class without re-running its inherited test_* methods."""
    for name in dir(cls):
        if name.startswith('test_') and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


def sha256_utf8(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _seed_canonical_task(canonical_root, task_id, comments, events=(), labels=None, status=None):
    state_path = canonical_root / 'canonical.json'
    state = json.loads(state_path.read_text(encoding='utf-8'))
    row = next(r for r in state['rows'] if r['id'] == task_id)
    row['comments'] = list(comments)
    if labels is not None:
        row['labels'] = list(labels)
    if status is not None:
        row['status'] = status
    for ev in events:
        state['rows'].append(ev)
    state_path.write_text(json.dumps(state), encoding='utf-8')


@only_own_tests
class CanonicalHistoryReads529Tests(fixes.CanonicalEndpointCase):
    """EndpointBackend + strict_canonical_endpoint (real briefing.execute)."""

    def _project_and_task(self, title='history 529 task'):
        alex, project = self._setup_project()
        created = self.create_task(alex, project, title, key='h529-create-' + title.replace(' ', '-'))
        self.assertEqual(201, created.status, created.data)
        return alex, project, created.data['id']

    def _history(self, token, project, task, params=None):
        qs = ('?' + urlencode(params)) if params else ''
        return self.request('GET', '/v1/projects/%s/tasks/%s/history%s' % (project, task, qs), token=token)

    def _entry(self, token, project, task, entry_id=None, raw_qs=None):
        if raw_qs is not None:
            qs = '?' + raw_qs if raw_qs else ''
        elif entry_id is not None:
            qs = '?' + urlencode({'entry_id': entry_id})
        else:
            qs = ''
        return self.request('GET', '/v1/projects/%s/tasks/%s/history/entry%s' % (project, task, qs), token=token)

    def test_max_attachment_bytes_constant_reused_without_second_literal(self):
        self.assertEqual(http_service.MAX_ATTACHMENT_BYTES, 65536)
        self.assertTrue(hasattr(briefing, 'HISTORY_WHOLE_ENTRY_BYTES'))
        self.assertIs(briefing.HISTORY_WHOLE_ENTRY_BYTES, http_service.MAX_ATTACHMENT_BYTES)

    def test_330_entry_task_newest_first_and_oldest_first_full_walk_reconstructs_exact_order(self):
        alex, project, task = self._project_and_task('330 entries')
        base = datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
        comments = [
            {'id': str(i + 1), 'author': 'alex',
             'created_at': (base + timedelta(seconds=i)).isoformat().replace('+00:00', 'Z'),
             'text': 'entry-%03d' % (i + 1)}
            for i in range(330)
        ]
        _seed_canonical_task(self.canonical_root, task, comments)

        # Page 1 newest-first immediately delivers the newest entries without walking 330 rows.
        first_newest = self._history(alex, project, task, {'order': 'newest', 'limit': 25, 'whole': 'true'})
        self.assertEqual(200, first_newest.status, first_newest.data)
        self.assertEqual('newest-first', first_newest.data['order'])
        self.assertEqual(330, first_newest.data['total'])
        self.assertEqual(25, len(first_newest.data['items']))
        self.assertEqual('entry-330', first_newest.data['items'][0]['body'])
        self.assertEqual('entry-306', first_newest.data['items'][-1]['body'])
        self.assertIn('order', first_newest.data.get('history_capabilities', []))
        self.assertIn('whole', first_newest.data.get('history_capabilities', []))
        self.assertIsNotNone(first_newest.data['next_cursor'])

        # Full newest-first walk matches exact reverse of full oldest-first walk.
        newest_ids, cursor, pages = [], None, 0
        while pages < 30:
            pages += 1
            params = {'order': 'newest', 'limit': 50, 'whole': 'true'}
            if cursor:
                params['cursor'] = cursor
            resp = self._history(alex, project, task, params)
            self.assertEqual(200, resp.status, resp.data)
            newest_ids.extend(item['entry_id'] for item in resp.data['items'])
            cursor = resp.data['next_cursor']
            if not cursor:
                break
        self.assertIsNone(cursor)
        self.assertEqual(330, len(newest_ids))
        self.assertEqual(330, len(set(newest_ids)))

        oldest_ids, cursor, pages = [], None, 0
        while pages < 30:
            pages += 1
            params = {'order': 'oldest', 'limit': 50, 'whole': 'true'}
            if cursor:
                params['cursor'] = cursor
            resp = self._history(alex, project, task, params)
            self.assertEqual(200, resp.status, resp.data)
            oldest_ids.extend(item['entry_id'] for item in resp.data['items'])
            cursor = resp.data['next_cursor']
            if not cursor:
                break
        self.assertIsNone(cursor)
        self.assertEqual(oldest_ids[::-1], newest_ids)

    def test_exact_timestamp_ties_same_second_boundaries_and_timezone_offsets(self):
        alex, project, task = self._project_and_task('ties and offsets')
        comments = [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T10:00:00Z', 'text': 'before'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T10:00:01Z', 'text': 'tie-a'},
            {'id': '3', 'author': 'alex', 'created_at': '2026-02-01T10:00:01+00:00', 'text': 'tie-b'},
            {'id': '4', 'author': 'alex', 'created_at': '2026-02-01T12:00:01+02:00', 'text': 'tie-c'},
            {'id': '5', 'author': 'alex', 'created_at': '2026-02-01T10:00:02Z', 'text': 'after'},
        ]
        _seed_canonical_task(self.canonical_root, task, comments)

        # Inclusive since= expressed with +02:00 offset equals 10:00:01Z.
        resp = self._history(alex, project, task, {
            'since': '2026-02-01T12:00:01+02:00', 'order': 'oldest', 'limit': 10, 'whole': 'true',
        })
        self.assertEqual(200, resp.status, resp.data)
        self.assertEqual('2026-02-01T10:00:01Z', resp.data['since'])
        self.assertTrue(resp.data['since_inclusive'])
        self.assertEqual(4, resp.data['total'])
        self.assertEqual(['tie-a', 'tie-b', 'tie-c', 'after'], [i['body'] for i in resp.data['items']])

        # Newest-first reverses the exact same deterministic tie order.
        rev = self._history(alex, project, task, {
            'since': '2026-02-01T10:00:01Z', 'order': 'newest', 'limit': 10, 'whole': 'true',
        })
        self.assertEqual(200, rev.status, rev.data)
        self.assertEqual(4, rev.data['total'])
        self.assertEqual(['after', 'tie-c', 'tie-b', 'tie-a'], [i['body'] for i in rev.data['items']])

    def test_comments_only_newest_first_query(self):
        alex, project, task = self._project_and_task('comments only')
        comments = [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'c1'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:03Z', 'text': 'c2'},
        ]
        events = [{
            'id': task + '-ev1', 'issue_type': 'event', 'title': 'status changed',
            'description': 'moved to in_progress', 'created_by': 'alex',
            'created_at': '2026-02-01T00:00:02Z',
            'dependencies': [{'type': 'parent-child', 'depends_on_id': task}],
        }]
        _seed_canonical_task(self.canonical_root, task, comments, events=events)

        resp = self._history(alex, project, task, {
            'kind': 'comment', 'order': 'newest', 'limit': 10, 'whole': 'true',
        })
        self.assertEqual(200, resp.status, resp.data)
        self.assertEqual(2, resp.data['total'])
        self.assertEqual(['c2', 'c1'], [i['body'] for i in resp.data['items']])
        self.assertTrue(all(i['kind'] == 'comment' for i in resp.data['items']))

    def test_invalid_and_duplicate_selectors_refused_and_unknown_query_keys_ignored(self):
        alex, project, task = self._project_and_task('selector validation')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'hi'},
        ])
        # Condition 2 & GO-529 Ruling 1: invalid values refused with 400 (no asc/desc aliases).
        bad_queries = [
            'order=desc',
            'order=asc',
            'order=NEWEST',
            'order=newest&recent=2',
            'order=oldest&recent=2',
            'since=2026-02-01T00:00:00',       # naive timestamp (no offset)
            'since=not-a-timestamp',
            'since=',
            'whole=1',
            'whole=yes',
            'whole=',
            'order=oldest&order=newest',       # duplicate
            'since=2026-02-01T00:00:00Z&since=2026-02-01T00:00:01Z',
            'whole=true&whole=false',
            'latest_checkpoint=true&order=newest',
            'latest_checkpoint=true&since=2026-02-01T00:00:00Z',
            'latest_checkpoint=true&whole=true',
        ]
        for qs in bad_queries:
            with self.subTest(qs=qs):
                resp = self.request('GET', '/v1/projects/%s/tasks/%s/history?%s' % (project, task, qs), token=alex)
                self.assertEqual(400, resp.status, (qs, resp.data))

        # GO-529 Ruling 1: unknown query keys MUST still be ignored (200), not 400.
        unknown = self.request('GET', '/v1/projects/%s/tasks/%s/history?unknown_future_key=1&limit=5'
                               % (project, task), token=alex)
        self.assertEqual(200, unknown.status, unknown.data)

    def test_multi_page_cursor_swaps_refused(self):
        alex, project, task = self._project_and_task('cursor swaps')
        comments = [
            {'id': str(i + 1), 'author': 'alex',
             'created_at': '2026-02-01T00:00:%02dZ' % (i + 1), 'text': 'm%d' % (i + 1)}
            for i in range(6)
        ]
        _seed_canonical_task(self.canonical_root, task, comments)

        page1 = self._history(alex, project, task, {'order': 'newest', 'limit': 2, 'whole': 'true'})
        self.assertEqual(200, page1.status, page1.data)
        cur = page1.data['next_cursor']
        self.assertIsNotNone(cur)

        # Continuing with matching selectors returns page 2 in newest-first order with whole bodies.
        page2 = self._history(alex, project, task, {'order': 'newest', 'limit': 2, 'whole': 'true', 'cursor': cur})
        self.assertEqual(200, page2.status, page2.data)
        self.assertEqual(['m4', 'm3'], [i['body'] for i in page2.data['items']])
        self.assertTrue(all('body_sha256' in i for i in page2.data['items']))

        # Swapping order, whole, since, kind, or omitting selectors must be refused (409).
        swaps = [
            {'order': 'oldest', 'limit': 2, 'whole': 'true', 'cursor': cur},
            {'order': 'newest', 'limit': 2, 'whole': 'false', 'cursor': cur},
            {'order': 'newest', 'limit': 2, 'cursor': cur},
            {'order': 'newest', 'limit': 2, 'whole': 'true', 'since': '2026-02-01T00:00:02Z', 'cursor': cur},
            {'order': 'newest', 'limit': 2, 'whole': 'true', 'kind': 'comment', 'cursor': cur},
            {'limit': 2, 'cursor': cur},
        ]
        for params in swaps:
            with self.subTest(params=params):
                resp = self._history(alex, project, task, params)
                self.assertEqual(409, resp.status, (params, resp.data))

    def test_whole_unicode_body_integrity_length_sha256_and_text_alias(self):
        alex, project, task = self._project_and_task('unicode whole')
        unicode_body = '  Leading spaces\nLine2 \u2603 café 日本語 🚀\r\n' + ('é' * 3000) + '\nTrailing  '
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': unicode_body},
        ])

        # Legacy read fragments this >4 KiB body and carries no body_sha256 / text alias.
        legacy = self._history(alex, project, task, {'limit': 5})
        self.assertEqual(200, legacy.status, legacy.data)
        self.assertGreater(len(legacy.data['items']), 1)
        self.assertNotIn('body_sha256', legacy.data['items'][0])
        self.assertNotIn('text', legacy.data['items'][0])
        self.assertNotIn('history_capabilities', legacy.data)

        # Opt-in whole=true returns ONE unfragmented entry with exact body, alias text, bytes, and sha256.
        whole = self._history(alex, project, task, {'whole': 'true', 'limit': 5})
        self.assertEqual(200, whole.status, whole.data)
        self.assertTrue(whole.data['whole'])
        self.assertEqual(1, len(whole.data['items']))
        item = whole.data['items'][0]
        self.assertEqual(unicode_body, item['body'])
        self.assertEqual(unicode_body, item['text'])
        self.assertEqual(len(unicode_body.encode('utf-8')), item['body_bytes'])
        self.assertEqual(len(unicode_body), item['body_total_chars'])
        self.assertEqual(sha256_utf8(unicode_body), item['body_sha256'])
        self.assertFalse(item['continued'])

    def test_whole_64kib_boundary_and_over_limit_legacy_body_refused_413(self):
        alex, project, task = self._project_and_task('64kib boundary')
        exact_64k = 'a' * http_service.MAX_ATTACHMENT_BYTES
        over_64k = 'b' * (http_service.MAX_ATTACHMENT_BYTES + 1)
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': exact_64k},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': over_64k},
        ])

        # Page 1 delivers the valid 64 KiB entry and returns a continuation pointing at entry 2.
        page1 = self._history(alex, project, task, {'whole': 'true', 'limit': 5})
        self.assertEqual(200, page1.status, page1.data)
        self.assertEqual(1, len(page1.data['items']))
        self.assertEqual(http_service.MAX_ATTACHMENT_BYTES, page1.data['items'][0]['body_bytes'])
        self.assertEqual(sha256_utf8(exact_64k), page1.data['items'][0]['body_sha256'])
        self.assertIsNotNone(page1.data['next_cursor'])

        # Continuing at the over-limit legacy entry returns explicit 413 payload_too_large.
        page2 = self._history(alex, project, task, {'whole': 'true', 'limit': 5, 'cursor': page1.data['next_cursor']})
        self.assertEqual(413, page2.status, page2.data)
        self.assertEqual('payload_too_large', page2.data['error']['code'])

        # Single-entry lookup: exact 64 KiB succeeds; 64 KiB + 1 returns explicit 413.
        ok_entry = self._entry(alex, project, task, '%s-c1' % task)
        self.assertEqual(200, ok_entry.status, ok_entry.data)
        self.assertEqual(http_service.MAX_ATTACHMENT_BYTES, ok_entry.data['entry']['body_bytes'])
        self.assertEqual(sha256_utf8(exact_64k), ok_entry.data['entry']['body_sha256'])

        over_entry = self._entry(alex, project, task, '%s-c2' % task)
        self.assertEqual(413, over_entry.status, over_entry.data)
        self.assertEqual('payload_too_large', over_entry.data['error']['code'])

    def test_whole_1mib_page_byte_limit_returns_exact_continuation_and_makes_progress(self):
        alex, project, task = self._project_and_task('1mib page cap')
        # 12 comments of 60 KiB each; with both body and text aliases (~120 KiB/item), 12 items > 1 MiB.
        chunk = 'z' * (60 * 1024)
        comments = [
            {'id': str(i + 1), 'author': 'alex',
             'created_at': '2026-02-01T00:00:%02dZ' % (i + 1),
             'text': ('c%02d-' % (i + 1)) + chunk}
            for i in range(12)
        ]
        _seed_canonical_task(self.canonical_root, task, comments)

        walked, cursor, page_count = [], None, 0
        while page_count < 10:
            page_count += 1
            params = {'whole': 'true', 'limit': 50}
            if cursor:
                params['cursor'] = cursor
            resp = self._history(alex, project, task, params)
            self.assertEqual(200, resp.status, resp.data)
            encoded_len = len(resp.body)
            self.assertLessEqual(encoded_len, 1024 * 1024)
            self.assertGreater(len(resp.data['items']), 0)
            walked.extend(resp.data['items'])
            cursor = resp.data['next_cursor']
            if not cursor:
                break
        self.assertGreaterEqual(page_count, 2, '12 x ~120 KiB items must span at least 2 pages under 1 MiB cap')
        self.assertEqual(12, len(walked))
        self.assertEqual([c['text'] for c in comments], [i['body'] for i in walked])

    def test_entry_lookup_exact_comment_and_event_returns_whole_body_and_sha256(self):
        alex, project, task = self._project_and_task('entry lookup')
        long_text = 'whole-entry-comment-' + ('é' * 3000)
        events = [{
            'id': task + '-ev1', 'issue_type': 'event', 'title': 'state',
            'description': 'event-body-text', 'created_by': 'alex',
            'created_at': '2026-02-01T00:00:02Z',
            'dependencies': [{'type': 'parent-child', 'depends_on_id': task}],
        }]
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '7', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': long_text},
        ], events=events)

        c_resp = self._entry(alex, project, task, '%s-c7' % task)
        self.assertEqual(200, c_resp.status, c_resp.data)
        self.assertEqual('%s-c7' % task, c_resp.data['entry_id'])
        self.assertEqual(long_text, c_resp.data['entry']['body'])
        self.assertEqual(long_text, c_resp.data['entry']['text'])
        self.assertEqual(len(long_text.encode('utf-8')), c_resp.data['entry']['body_bytes'])
        self.assertEqual(sha256_utf8(long_text), c_resp.data['entry']['body_sha256'])
        self.assertFalse(c_resp.data['entry']['continued'])

        e_resp = self._entry(alex, project, task, task + '-ev1')
        self.assertEqual(200, e_resp.status, e_resp.data)
        self.assertEqual('event-body-text', e_resp.data['entry']['body'])
        self.assertEqual(sha256_utf8('event-body-text'), e_resp.data['entry']['body_sha256'])

    def test_entry_lookup_wrong_task_refused_404(self):
        alex, project, task_a = self._project_and_task('task a')
        task_b = self.create_task(alex, project, 'task b', key='h529-task-b').data['id']
        _seed_canonical_task(self.canonical_root, task_a, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'secret-in-a'},
        ])
        # Positive control: exact task succeeds before checking wrong task returns 404.
        ok = self._entry(alex, project, task_a, '%s-c1' % task_a)
        self.assertEqual(200, ok.status, ok.data)
        resp = self._entry(alex, project, task_b, '%s-c1' % task_a)
        self.assertEqual(404, resp.status, resp.data)

    def test_entry_lookup_wrong_project_refused_404(self):
        alex, project_a, task_a = self._project_and_task('proj a task')
        admin = self.admin_token()
        project_b = self.create_project(admin, 'Other Project')
        _seed_canonical_task(self.canonical_root, task_a, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'only-in-a'},
        ])
        ok = self._entry(alex, project_a, task_a, '%s-c1' % task_a)
        self.assertEqual(200, ok.status, ok.data)
        # Requesting task_a's entry under another project (ungranted or nonexistent) is refused.
        resp = self._entry(alex, project_b, task_a, '%s-c1' % task_a)
        self.assertIn(resp.status, (403, 404), resp.data)
        missing_proj = self._entry(alex, 'no-such-project', task_a, '%s-c1' % task_a)
        self.assertIn(missing_proj.status, (403, 404), missing_proj.data)

    def test_entry_lookup_hidden_record_anchor_and_reserved_comment_refused_404(self):
        alex, project, task = self._project_and_task('normal task')
        anchor = self.create_task(alex, project, 'anchor task', key='h529-anchor').data['id']
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'visible'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z',
             'text': 'Kind: reference-entry-v1\n{"key": "ref.secret"}'},
        ])
        _seed_canonical_task(self.canonical_root, anchor, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z',
             'text': 'Kind: reference-entry-v1\n{"key": "ref.anchor"}'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'anchor body'},
        ], labels=['reference'], status='closed')

        # Positive control: ordinary comment on the normal task is readable.
        ok = self._entry(alex, project, task, '%s-c1' % task)
        self.assertEqual(200, ok.status, ok.data)

        # Reserved comment on an ordinary task is hidden from both /history and /history/entry.
        res_comment = self._entry(alex, project, task, '%s-c2' % task)
        self.assertEqual(404, res_comment.status, res_comment.data)

        # Record-anchor task is refused 404 on /history/entry just like /history.
        res_anchor = self._entry(alex, project, anchor, '%s-c2' % anchor)
        self.assertEqual(404, res_anchor.status, res_anchor.data)

    def test_entry_lookup_denied_reader_refused(self):
        alex, project, task = self._project_and_task('denied reader')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'private'},
        ])
        ok = self._entry(alex, project, task, '%s-c1' % task)
        self.assertEqual(200, ok.status, ok.data)
        admin = self.admin_token()
        self.create_account(admin, 'outsider', 'outsider-pass-1')
        outsider = self.login('outsider', 'outsider-pass-1')[0]
        resp = self._entry(outsider, project, task, '%s-c1' % task)
        self.assertIn(resp.status, (403, 404), resp.data)
        anon = self._entry(None, project, task, '%s-c1' % task)
        self.assertEqual(401, anon.status, anon.data)

    def test_entry_lookup_revoked_reader_refused(self):
        alex, project, task = self._project_and_task('revoked reader')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'visible-before-revoke'},
        ])
        made = self.request('POST', '/v1/agents',
                            {'name': 'ReaderBot', 'working_directory': '/tmp/reader', 'projects': [project]},
                            token=alex, key='h529-agent-01')
        self.assertEqual(201, made.status, made.data)
        agent_id = made.data['agent']['id']
        secret = made.data['credential']['secret']
        cred_id = made.data['credential']['id']

        before = self._entry(secret, project, task, '%s-c1' % task)
        self.assertEqual(200, before.status, before.data)

        rev = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (agent_id, cred_id),
                           token=alex, key='h529-revoke-01')
        self.assertEqual(204, rev.status, rev.body)

        after = self._entry(secret, project, task, '%s-c1' % task)
        self.assertEqual(401, after.status, after.data)

    def test_entry_lookup_unknown_id_returns_404_vs_backend_failure_not_404(self):
        alex, project, task = self._project_and_task('unknown vs failure')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'exists'},
        ])

        missing_param = self._entry(alex, project, task, raw_qs='')
        self.assertEqual(400, missing_param.status, missing_param.data)

        unknown = self._entry(alex, project, task, '%s-c9999' % task)
        self.assertEqual(404, unknown.status, unknown.data)

        # Backend failure MUST NOT be disguised as 404.
        real_endpoint = self.backend._endpoint
        def boom(action, *args, **kwargs):
            if action == 'history':
                return {'returncode': 1, 'stdout': '', 'stderr': 'database locked\n'}
            return real_endpoint(action, *args, **kwargs)
        with mock.patch.object(self.backend, '_endpoint', side_effect=boom):
            failed = self._entry(alex, project, task, '%s-c1' % task)
        self.assertGreaterEqual(failed.status, 500, failed.data)

    def test_old_canonical_endpoint_returns_501_not_implemented_for_new_modes(self):
        alex, project, task = self._project_and_task('old endpoint')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'hello'},
        ])
        real_endpoint = self.backend._endpoint

        def old_endpoint(action, project_id, actor, args, *rest, **kwargs):
            if action == 'history' and any(f in args for f in ('--whole', '--order', '--entry-id', '--whole-budget')):
                return {'returncode': 2, 'stdout': '', 'stderr': 'ValueError: unrecognized arguments: %s\n' % ' '.join(args)}
            return real_endpoint(action, project_id, actor, args, *rest, **kwargs)

        with mock.patch.object(self.backend, '_endpoint', side_effect=old_endpoint):
            r_whole = self._history(alex, project, task, {'whole': 'true', 'limit': 5})
            r_order = self._history(alex, project, task, {'order': 'newest', 'limit': 5})
            r_entry = self._entry(alex, project, task, '%s-c1' % task)
            # Plain default read still succeeds on the old endpoint.
            r_plain = self._history(alex, project, task, {'limit': 5})
        self.assertEqual(501, r_whole.status, r_whole.data)
        self.assertEqual(501, r_order.status, r_order.data)
        self.assertEqual(501, r_entry.status, r_entry.data)
        self.assertEqual(200, r_plain.status, r_plain.data)

    def test_default_history_brief_wait_payloads_and_activity_fingerprints_unchanged(self):
        alex, project, task = self._project_and_task('defaults unchanged')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'one'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'two'},
        ])
        plain = self._history(alex, project, task, {'limit': 5})
        self.assertEqual(200, plain.status, plain.data)
        # Default /history carries no opt-in keys.
        for key in ('history_capabilities', 'since', 'since_inclusive', 'whole'):
            self.assertNotIn(key, plain.data)
        for item in plain.data['items']:
            self.assertNotIn('text', item)
            self.assertNotIn('body_sha256', item)
            self.assertNotIn('body_bytes', item)

        # Brief carries no opt-in history keys and preserves its activity_cursor.
        brief_resp = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (project, task), token=alex)
        self.assertEqual(200, brief_resp.status, brief_resp.data)
        self.assertEqual(plain.data['activity_cursor'], brief_resp.data['activity_cursor'])
        self.assertNotIn('history_capabilities', brief_resp.data)
        self.assertNotIn('body_sha256', json.dumps(brief_resp.data))

        # Opt-in read works while leaving activity_cursor identical.
        opt = self._history(alex, project, task, {'order': 'newest', 'whole': 'true', 'limit': 5})
        self.assertEqual(200, opt.status, opt.data)
        self.assertEqual(plain.data['activity_cursor'], opt.data['activity_cursor'])
        self.assertIn('history_capabilities', opt.data)

        # Positive control: http_client.Client succeeds against the new server with new modes + entry lookup.
        cli = http_client.Client('http://127.0.0.1:%d' % self.port).use_credential(alex)
        cli_hist = cli.history(project, task, limit=5, order='newest',
                               since='2026-02-01T00:00:01Z', whole=True)
        self.assertEqual('newest-first', cli_hist['order'])
        self.assertTrue(cli_hist['whole'])
        self.assertEqual(['two', 'one'], [i['body'] for i in cli_hist['items']])
        cli_one = cli.history_entry(project, task, '%s-c2' % task)
        self.assertEqual('two', cli_one['entry']['body'])
        self.assertEqual(sha256_utf8('two'), cli_one['entry']['body_sha256'])

        # Preserved checkpoint/delta semantics (since_checkpoint=true + whole=true).
        cp_resp = self._history(alex, project, task, {'since_checkpoint': 'true', 'whole': 'true', 'limit': 5})
        self.assertEqual(200, cp_resp.status, cp_resp.data)
        self.assertIn('checkpoint_coverage', cp_resp.data)
        self.assertIn('unverified_entries', cp_resp.data)
        self.assertTrue(cp_resp.data['whole'])

    # -- r3 fail-first pins (rc-529r1.json) ----------------------------------
    def test_r3_child_event_reserved_comment_excluded_from_history_and_entry_404(self):
        alex, project, task = self._project_and_task('child event reserved')
        over_reserved = 'Kind: reference-entry-v1\n' + ('x' * (http_service.MAX_ATTACHMENT_BYTES + 100))
        events = [{
            'id': task + '-ev1', 'issue_type': 'event', 'title': 'child event',
            'description': 'event-visible', 'created_by': 'alex',
            'created_at': '2026-02-01T00:00:02Z',
            'dependencies': [{'type': 'parent-child', 'depends_on_id': task}],
            'comments': [
                {'id': '10', 'author': 'alex', 'created_at': '2026-02-01T00:00:03Z',
                 'text': 'Kind: reference-entry-v1\n{"key": "child.secret"}'},
                {'id': '11', 'author': 'alex', 'created_at': '2026-02-01T00:00:04Z',
                 'text': over_reserved},
                {'id': '12', 'author': 'alex', 'created_at': '2026-02-01T00:00:05Z',
                 'text': 'ordinary child event comment'},
            ],
        }]
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'parent comment'},
        ], events=events)

        whole = self._history(alex, project, task, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        ids = [i['entry_id'] for i in whole.data['items']]
        self.assertIn('%s-ev1-c12' % task, ids)
        self.assertNotIn('%s-ev1-c10' % task, ids)
        self.assertNotIn('%s-ev1-c11' % task, ids)

        # Exact entry lookups for reserved comments on child event must return 404 (not 200 or 413).
        r10 = self._entry(alex, project, task, '%s-ev1-c10' % task)
        self.assertEqual(404, r10.status, r10.data)
        r11 = self._entry(alex, project, task, '%s-ev1-c11' % task)
        self.assertEqual(404, r11.status, r11.data)

    def test_r3_anchor_flip_between_gate_and_snapshot_refused_404(self):
        alex, project, task = self._project_and_task('anchor flip')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'before flip'},
        ], labels=['reference'])
        # Positive control: before the record comment arrives, the row is NOT yet an anchor.
        self.assertEqual(200, self._entry(alex, project, task, '%s-c1' % task).status)

        real_get_task = self.backend.get_task
        flipped = [False]

        def get_task_then_flip(pid, tid):
            row = real_get_task(pid, tid)
            if tid == task and not flipped[0]:
                flipped[0] = True
                # Flip row into a true record anchor between gate read and snapshot read.
                _seed_canonical_task(self.canonical_root, task, [
                    {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'before flip'},
                    {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z',
                     'text': 'Kind: reference-entry-v1\n{"key": "flipped.anchor"}'},
                ], labels=['reference'], status='closed')
            return row

        with mock.patch.object(self.backend, 'get_task', side_effect=get_task_then_flip):
            entry_resp = self._entry(alex, project, task, '%s-c1' % task)
        self.assertEqual(404, entry_resp.status, entry_resp.data)

        # Reset and verify /history also refuses 404 when row flips between gate and snapshot.
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'before flip'},
        ], labels=['reference'], status='open')
        flipped[0] = False
        with mock.patch.object(self.backend, 'get_task', side_effect=get_task_then_flip):
            hist_resp = self._history(alex, project, task, {'whole': 'true', 'limit': 5})
        self.assertEqual(404, hist_resp.status, hist_resp.data)

    def test_r3_opt_in_cursors_stay_under_max_cursor_at_max_project_and_task_ids(self):
        alex, _orig_proj, _orig_task = self._project_and_task('cursor len seed')
        # Register a max-length 24-char project id and 128-char task id with prefixed UUID checkpoint.
        long_proj = self.create_project(alex, 'MaxProj24', project_id='p' * 24)
        self.assertEqual(24, len(long_proj))
        long_task = 't' + ('a' * 127)
        self.assertEqual(128, len(long_task))
        prefixed_cp_id = '%s-c01a1608e-f8f1-75f5-a4c6-eacb09ed6ee3' % long_task
        state_path = self.canonical_root / 'canonical.json'
        state = json.loads(state_path.read_text(encoding='utf-8'))
        cp_payload = {
            'schema_version': 1, 'task': long_task, 'previous': None,
            'activity_cursor': 'x', 'source_commit': fixes.COMMIT, 'branch': 'b',
            'intent': 'i', 'acceptance': 'a', 'summary': 's', 'next_action': 'n',
            'open_items': [], 'resolved': [],
        }
        comments = [
            {'id': prefixed_cp_id, 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z',
             'text': 'Kind: task-checkpoint-v1\n' + json.dumps(cp_payload)},
        ] + [
            {'id': '%s-c%04d' % (long_task, i), 'author': 'alex',
             'created_at': '2026-02-01T00:01:%02dZ' % (i + 1),
             'text': 'msg-%02d' % i}
            for i in range(6)
        ]
        state['rows'].append(dict(state['rows'][0], id=long_task, title='max id task', comments=comments))
        state_path.write_text(json.dumps(state), encoding='utf-8')

        base_params = {
            'kind': 'comment', 'order': 'newest', 'since': '2026-02-01T00:01:01Z',
            'whole': 'true', 'since_checkpoint': 'true', 'limit': 2,
        }
        walked, cur, pages = [], None, 0
        while pages < 10:
            pages += 1
            params = dict(base_params)
            if cur:
                params['cursor'] = cur
            resp = self._history(alex, long_proj, long_task, params)
            self.assertEqual(200, resp.status, (pages, resp.data))
            walked.extend(i['body'] for i in resp.data['items'])
            cur = resp.data['next_cursor']
            if cur is not None:
                self.assertLessEqual(len(cur), http_service.MAX_CURSOR,
                                     'cursor length %d exceeds MAX_CURSOR=%d' % (len(cur), http_service.MAX_CURSOR))
            else:
                break
        self.assertEqual(['msg-05', 'msg-04', 'msg-03', 'msg-02', 'msg-01', 'msg-00'], walked)

    def test_r3_entry_lookup_accepts_long_emitted_id_for_128_char_task(self):
        alex, project, _orig = self._project_and_task('long id seed')
        long_task = 't' + ('b' * 127)
        prefixed_cid = '%s-c01a1608e-f8f1-75f5-a4c6-eacb09ed6ee3' % long_task
        state_path = self.canonical_root / 'canonical.json'
        state = json.loads(state_path.read_text(encoding='utf-8'))
        state['rows'].append(dict(state['rows'][0], id=long_task, title='long emitted id', comments=[
            {'id': prefixed_cid, 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'long-id-body'},
        ]))
        state_path.write_text(json.dumps(state), encoding='utf-8')

        whole = self._history(alex, project, long_task, {'whole': 'true', 'limit': 5})
        self.assertEqual(200, whole.status, whole.data)
        emitted_id = whole.data['items'][0]['entry_id']
        self.assertGreater(len(emitted_id), 200)
        one = self._entry(alex, project, long_task, emitted_id)
        self.assertEqual(200, one.status, one.data)
        self.assertEqual('long-id-body', one.data['entry']['body'])
        self.assertEqual(sha256_utf8('long-id-body'), one.data['entry']['body_sha256'])

    def test_r3_canonical_page_budget_exact_1mib_and_tiny_budget_never_loops(self):
        alex, project, task = self._project_and_task('exact 1mib')
        # 8 legal 65,345-byte bodies: previously exceeded 1,048,576 bytes in pretty-printed canonical JSON.
        body_65k = 'q' * 65345
        comments = [
            {'id': str(i + 1), 'author': 'alex',
             'created_at': '2026-02-01T00:00:%02dZ' % (i + 1), 'text': body_65k}
            for i in range(8)
        ]
        _seed_canonical_task(self.canonical_root, task, comments)

        # Direct canonical briefing.history_page pretty-printed output must stay <= 1 MiB.
        state = json.loads((self.canonical_root / 'canonical.json').read_text(encoding='utf-8'))
        snap = briefing.snapshot(state['rows'], project, task)
        canon_page = briefing.history_page(snap, project, task, limit=20, whole=True)
        canon_page['captured_at'] = '2026-02-01T00:00:00+00:00'
        canon_bytes = len((json.dumps(canon_page, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        self.assertLessEqual(canon_bytes, 1024 * 1024, 'canonical JSON %d > 1 MiB' % canon_bytes)
        self.assertGreater(len(canon_page['entries']), 0)

        # Tiny --whole-budget smaller than first item must report over_limit, NEVER empty page + same cursor.
        tiny = briefing.history_page(snap, project, task, limit=5, whole=True, whole_page_bytes=100)
        self.assertTrue(tiny.get('over_limit'), tiny)
        self.assertIsNone(tiny.get('next_cursor'))

        # HTTP serialized wire bytes must also stay strictly <= 1 MiB across the full walk.
        walked, cur, pages = 0, None, 0
        while pages < 10:
            pages += 1
            params = {'whole': 'true', 'limit': 20}
            if cur:
                params['cursor'] = cur
            resp = self._history(alex, project, task, params)
            self.assertEqual(200, resp.status, resp.data)
            self.assertLessEqual(len(resp.body), 1024 * 1024, 'HTTP wire bytes %d > 1 MiB' % len(resp.body))
            walked += len(resp.data['items'])
            cur = resp.data['next_cursor']
            if not cur:
                break
        self.assertEqual(8, walked)

    def test_r3_over_limit_413_returns_skip_cursor_to_read_later_entries(self):
        alex, project, task = self._project_and_task('skip over limit')
        over_body = 'x' * (http_service.MAX_ATTACHMENT_BYTES + 10)
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'first-ok'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': over_body},
            {'id': '3', 'author': 'alex', 'created_at': '2026-02-01T00:00:03Z', 'text': 'third-after-over'},
        ])
        p1 = self._history(alex, project, task, {'whole': 'true', 'limit': 5})
        self.assertEqual(200, p1.status, p1.data)
        self.assertEqual(['first-ok'], [i['body'] for i in p1.data['items']])
        p2 = self._history(alex, project, task, {'whole': 'true', 'limit': 5, 'cursor': p1.data['next_cursor']})
        self.assertEqual(413, p2.status, p2.data)
        skip_cur = p2.data['error']['detail'].get('next_cursor')
        self.assertTrue(skip_cur, p2.data)
        p3 = self._history(alex, project, task, {'whole': 'true', 'limit': 5, 'cursor': skip_cur})
        self.assertEqual(200, p3.status, p3.data)
        self.assertEqual(['third-after-over'], [i['body'] for i in p3.data['items']])
        self.assertIsNone(p3.data['next_cursor'])

    def test_r3_since_overflow_returns_400(self):
        alex, project, task = self._project_and_task('since overflow')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'hi'},
        ])
        for bad in ('0001-01-01T00:00:00+14:00', '9999-12-31T23:59:59-14:00'):
            with self.subTest(since=bad):
                resp = self._history(alex, project, task, {'since': bad})
                self.assertEqual(400, resp.status, resp.data)

    # -- r4 fail-first pins (rc-529r3.json) ----------------------------------
    def test_r4_pre_r3_snapshot_without_rules_version_refused_on_continuation(self):
        import base64
        import briefing as briefing_mod
        alex, project, task = self._project_and_task('snapshot rules version')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'ordinary-1'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'ordinary-2'},
        ])
        # Build a pre-r3-shaped saved snapshot file (no `rules_version` field, exact 3c470980 layout)
        # containing a leaked reserved child-event comment, written into the real canonical stub
        # cache directory (self.canonical_root / project / '.history-snapshots').
        stale_data = {
            'project': project,
            'task': task,
            'entries': [
                {'entry_id': '%s-c1' % task, 'kind': 'comment', 'issue_id': task, 'issue_title': '',
                 'author': 'alex', 'timestamp': '2026-02-01T00:00:01Z', 'body': 'ordinary-1'},
                {'entry_id': '%s-ev1-c10' % task, 'kind': 'comment', 'issue_id': task + '-ev1', 'issue_title': '',
                 'author': 'alex', 'timestamp': '2026-02-01T00:00:02Z',
                 'body': 'Kind: reference-entry-v1\n{"key": "stale.secret"}'},
            ],
            'checkpoints': [],
            'invalid_checkpoints': [],
        }
        digest = briefing_mod.content_hash(stale_data)
        proj_dir = self.canonical_root / project
        cache_dir = proj_dir / '.history-snapshots'
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / (digest + '.json')).write_text(
            json.dumps({'captured_at': '2026-02-01T00:00:10+00:00', 'data': stale_data}),
            encoding='utf-8',
        )
        # Exact 3c470980 (r3) direct cursor payload (`v: 1`, no rules_version).
        stale_cursor = briefing_mod.token({
            'v': 1, 'kind': 'history', 'project': project, 'task': task,
            'snapshot': digest, 'since': None, 'index': 1, 'offset': 0,
        })
        # 1. Canonical continuation MUST refuse the unversioned pre-r3 snapshot with the restart error.
        with self.assertRaisesRegex(ValueError, 'unavailable/expired; restart history'):
            briefing_mod.execute(self.canonical_root, proj_dir, project, 'alex/session', 'history',
                                 [task, '--cursor', stale_cursor, '--json'], {}, lambda argv: '[]')

        # 2. HTTP continuation with a versioned packed cursor pointing at the unversioned snapshot
        # file on disk MUST be refused with 409 (pins briefing.execute rules_version check + 409 map).
        principal = self.service.authenticate(alex)
        stale_snap_b64 = base64.urlsafe_b64encode(bytes.fromhex(digest)).decode('ascii').rstrip('=')
        versioned_to_stale_file = http_service.make_cursor(
            principal, project + '/' + task, {'limit': '1'}, 1,
            [stale_snap_b64, 1, 0, briefing_mod.HISTORY_SNAPSHOT_RULES_VERSION],
            key=self.service.cursor_key(),
        )
        replayed_stale_file = self._history(alex, project, task, {'limit': 1, 'cursor': versioned_to_stale_file})
        self.assertEqual(409, replayed_stale_file.status, replayed_stale_file.data)
        self.assertIn('unavailable/expired; restart history', replayed_stale_file.data['error']['message'])

        # 3. Positive control: a fresh read writes a rules_version=2 snapshot to disk and continues cleanly.
        p1 = self._history(alex, project, task, {'limit': 1, 'whole': 'true'})
        self.assertEqual(200, p1.status, p1.data)
        self.assertTrue(p1.data['next_cursor'])
        p2 = self._history(alex, project, task, {'limit': 1, 'whole': 'true', 'cursor': p1.data['next_cursor']})
        self.assertEqual(200, p2.status, p2.data)
        self.assertEqual(['ordinary-2'], [i['body'] for i in p2.data['items']])

        # 4. Real pre-r4 (3c470980) 3-element packed cursor [snap_b64, 1, 0] (NOT packed by r4/r5)
        # replayed over HTTP against the LIVE rules_version=2 snapshot MUST be refused with 409
        # by _unpack_history_cursor (kills mutant r4_unpack_accept_pre_r4).
        live_state = http_service.read_cursor(
            principal, project + '/' + task, {'limit': '1', 'whole': 'true'}, p1.data['next_cursor'],
            key=self.service.cursor_key(),
        )
        live_snap_b64 = live_state['x'][0]
        pre_r4_packed_http_cursor = http_service.make_cursor(
            principal, project + '/' + task, {'limit': '1'}, 1,
            [live_snap_b64, 1, 0],  # exact 3c470980 packed list shape (no trailing rules_version)
            key=self.service.cursor_key(),
        )
        replayed_pre_r4 = self._history(alex, project, task, {'limit': 1, 'cursor': pre_r4_packed_http_cursor})
        self.assertEqual(409, replayed_pre_r4.status, replayed_pre_r4.data)
        self.assertIn('unavailable/expired; restart history', replayed_pre_r4.data['error']['message'])

    def test_r4_canonical_pretty_json_exact_1mib_limit(self):
        import briefing as briefing_mod
        rows = [{'id': 'T', 'comments': [
            {'id': str(i), 'created_at': '2026-01-01T00:00:00Z', 'author': 'a', 'text': 'x' * 65000}
            for i in range(8)
        ]}]

        def encode():
            snap = briefing_mod.snapshot(rows, 'pp', 'T')
            res = briefing_mod.history_page(snap, 'pp', 'T', limit=20, whole=True)
            res['captured_at'] = '2026-01-01T00:00:00.123456+00:00'
            return len((json.dumps(res, ensure_ascii=False, indent=2) + '\n').encode('utf-8')), res

        # Tune the 8 comments so that all 8 with `byte_limited: false` would be 1,048,577 bytes (2**20 + 1).
        size0, _ = encode()
        delta = (1024 * 1024 + 1) - size0
        add, odd = divmod(delta, 2)
        for c in rows[0]['comments']:
            count = min(add, 535)
            c['text'] += 'x' * count
            add -= count
        if odd:
            rows[0]['comments'][0]['author'] += 'b'

        size, res = encode()
        self.assertLessEqual(size, 1024 * 1024, 'canonical pretty JSON %d > 1 MiB' % size)
        self.assertTrue(res['byte_limited'])
        self.assertTrue(res['next_cursor'])

    def test_r4_endpoint_tracker_fault_with_anchor_text_stays_503(self):
        backend = object.__new__(http_service.EndpointBackend)
        backend._endpoint = mock.Mock(return_value={
            'returncode': 2,
            'fault': 'tracker',
            'stderr': 'fixture diagnostic: Task not found: record anchor',
        })
        with self.assertRaises(http_service.HttpError) as caught:
            backend._history_endpoint_call('pp', 'read', ['T', '--json'])
        self.assertEqual(503, caught.exception.status)

    def test_r4_child_event_row_that_is_record_anchor_excluded_404(self):
        alex, project, task = self._project_and_task('child event is anchor')
        events = [{
            'id': task + '-evanchor', 'issue_type': 'event', 'title': 'hidden child anchor',
            'description': 'child-anchor-description-secret', 'created_by': 'alex',
            'created_at': '2026-02-01T00:00:02Z',
            'labels': ['reference'], 'status': 'closed',
            'dependencies': [{'type': 'parent-child', 'depends_on_id': task}],
            'comments': [
                {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:03Z',
                 'text': 'Kind: reference-entry-v1\n{"key": "child.anchor.record"}'},
                {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:04Z',
                 'text': 'ordinary comment inside child anchor row'},
            ],
        }]
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'visible-parent'},
        ], events=events)

        whole = self._history(alex, project, task, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        ids = [i['entry_id'] for i in whole.data['items']]
        self.assertEqual(['%s-c1' % task], ids)
        self.assertNotIn('%s-evanchor' % task, ids)
        self.assertNotIn('%s-evanchor-c2' % task, ids)

        r_ev = self._entry(alex, project, task, '%s-evanchor' % task)
        self.assertEqual(404, r_ev.status, r_ev.data)
        r_c2 = self._entry(alex, project, task, '%s-evanchor-c2' % task)
        self.assertEqual(404, r_c2.status, r_c2.data)

    def test_r4_http_endpoint_4096_headroom_enforced_on_whole_page(self):
        alex, project, task = self._project_and_task('http headroom 4096')
        # 8 comments of 65,100 bytes each: canonical pretty JSON is ~1,046,200 bytes
        # (strictly between 1 MiB - 4096 = 1,044,480 and 1 MiB = 1,048,576).
        body = 'h' * 65100
        _seed_canonical_task(self.canonical_root, task, [
            {'id': str(i + 1), 'author': 'alex', 'created_at': '2026-02-01T00:00:%02dZ' % (i + 1), 'text': body}
            for i in range(8)
        ])
        p1 = self._history(alex, project, task, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, p1.status, p1.data)
        self.assertLessEqual(len(p1.body), 1024 * 1024 - 4096,
                             'HTTP page 1 (%d bytes) did not honor 4096-byte headroom' % len(p1.body))
        self.assertEqual(7, len(p1.data['items']))
        self.assertTrue(p1.data['next_cursor'])
        p2 = self._history(alex, project, task, {'whole': 'true', 'limit': 20, 'cursor': p1.data['next_cursor']})
        self.assertEqual(200, p2.status, p2.data)
        self.assertLessEqual(len(p2.body), 1024 * 1024)
        self.assertEqual(1, len(p2.data['items']))
        self.assertIsNone(p2.data['next_cursor'])

    # -- r5 fail-first pins (rc-529r4.json) ----------------------------------
    def test_r5_canonical_explicit_whole_false_applies_logical_visibility(self):
        alex, project, task = self._project_and_task('canonical whole false optin')
        events = [{
            'id': task + '-ev1', 'issue_type': 'event', 'title': 'child event',
            'description': 'child-event-visible', 'created_by': 'alex',
            'created_at': '2026-02-01T00:00:02Z',
            'dependencies': [{'type': 'parent-child', 'depends_on_id': task}],
            'comments': [
                {'id': '10', 'author': 'alex', 'created_at': '2026-02-01T00:00:03Z',
                 'text': 'Kind: reference-entry-v1\n{"key": "child.secret"}'},
            ],
        }]
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'ordinary-body'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:04Z',
             'text': 'Kind: reference-entry-v1\n{"key": "task.secret"}'},
        ], events=events)

        for params in (
            {'whole': 'false', 'limit': 20},
            {'whole': 'false', 'order': 'oldest', 'limit': 20},
            {'whole': 'false', 'order': 'newest', 'limit': 20},
            {'whole': 'false', 'since': '2026-02-01T00:00:00Z', 'limit': 20},
        ):
            with self.subTest(params=params):
                resp = self._history(alex, project, task, params)
                self.assertEqual(200, resp.status, resp.data)
                self.assertIn('history_capabilities', resp.data)
                self.assertFalse(resp.data['whole'])
                self.assertEqual(2, resp.data['total'])
                raw_text = resp.body.decode('utf-8')
                self.assertNotIn('child.secret', raw_text)
                self.assertNotIn('task.secret', raw_text)

        # Direct EndpointBackend call accepts opt_in=True separately from whole=False.
        direct = self.backend.task_history(project, task, 20, 0, whole=False, opt_in=True)
        self.assertEqual(2, direct['total'])

    def test_r5_continuation_generation_refuses_real_pre_r4_direct_and_string_cursors(self):
        import tempfile
        import briefing as briefing_mod

        # (a) Exact direct canonical cursor produced by r3 commit 3c470980 on the 2-comment
        # fixture (`pp`/`T`, comments ('one', 'two') at 2026-01-01T00:00:00Z).
        r3_direct_cursor = (
            'eyJpbmRleCI6MSwia2luZCI6Imhpc3RvcnkiLCJvZmZzZXQiOjAsInByb2plY3QiOiJwcCIs'
            'InNpbmNlIjpudWxsLCJzbmFwc2hvdCI6IjM3YTMwMTQ4YjdhNzIzYWVmNTAxMWE5N2Y0NDBk'
            'M2VhZTVmMzBhYmY1ZjBhOTE4ZDkzNjE3YzI1ZTE3MmJlYjIiLCJ0YXNrIjoiVCIsInYiOjF9'
        )
        rows = [dict(id='T', issue_type='task', title='Fixture', comments=[
            dict(id=str(i), author='a', text=word, created_at='2026-01-01T00:00:00Z')
            for i, word in enumerate(('one', 'two'), 1)
        ])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(briefing_mod, 'exported_rows', return_value=rows):
                # Fresh r5 read writes rules_version=2 snapshot on disk and returns a new cursor.
                fresh = json.loads(briefing_mod.execute(
                    root, root, 'pp', 'reader', 'history', ['T', '--json', '--limit', '1'], {}, None,
                ))
                current_cursor = fresh['next_cursor']
                self.assertNotEqual(r3_direct_cursor, current_cursor)
                # Fresh r5 continuation succeeds.
                nxt = json.loads(briefing_mod.execute(
                    root, root, 'pp', 'reader', 'history',
                    ['T', '--json', '--limit', '1', '--cursor', current_cursor], {}, None,
                ))
                self.assertEqual('two', nxt['entries'][0]['body'])
                # Real r3 direct cursor MUST STILL be refused even AFTER the fresh read upgraded
                # the saved snapshot file to rules_version=2.
                with self.assertRaisesRegex(ValueError, 'unavailable/expired; restart history'):
                    briefing_mod.execute(
                        root, root, 'pp', 'reader', 'history',
                        ['T', '--json', '--limit', '1', '--cursor', r3_direct_cursor], {}, None,
                    )

        # (c) Real pre-r3 (4aec2c8f) `kind=comment` raw string continuation cursor (`cursor['x']`
        # is a raw briefing token string with v=1) MUST be refused with 409 restart error even
        # after a fresh r5 read upgrades <digest>.json to rules_version=2.
        alex, project = self._setup_project()
        made = self.create_task(alex, project, 'd4 fixture', key='r5-d3-str-01')
        self.assertEqual(201, made.status, made.data)
        task = made.data['id']
        state_file = self.canonical_root / 'canonical.json'
        data = json.loads(state_file.read_text(encoding='utf-8'))
        row = next(r for r in data['rows'] if r['id'] == task)
        row['created_at'] = row['updated_at'] = '2026-01-01T00:00:00Z'
        row['comments'] = [
            {'id': '1', 'text': 'ordinary-1', 'author': 'alex', 'created_at': '2026-01-01T00:00:01Z'},
            {'id': '2', 'text': 'ordinary-2', 'author': 'alex', 'created_at': '2026-01-01T00:00:02Z'},
        ]
        state_file.write_text(json.dumps(data), encoding='utf-8')
        # Fresh r5 read writes rules_version=2 snapshot to disk.
        fresh_http = self._history(alex, project, task, {'kind': 'comment', 'limit': 1})
        self.assertEqual(200, fresh_http.status, fresh_http.data)

        # Exact raw string cursor produced by commit 4aec2c8f (main) for GET /history?kind=comment&limit=1
        # on project='alpha', task='kittrial-5bb.1' with the exact comments above.
        main_4aec_kind_string_x = (
            'eyJlbnRyeV9raW5kIjoiY29tbWVudCIsImluZGV4IjoxLCJraW5kIjoiaGlzdG9yeSIsIm9m'
            'ZnNldCI6MCwicHJvamVjdCI6ImFscGhhIiwic2luY2UiOm51bGwsInNuYXBzaG90IjoiYzA3'
            'MzM0MmFhYjQxOTEzNWMzMjcwYTcxNDI3OGQ1ZmYyOGNhY2NlNjc1MDkzNmZiMWNiZTlkOWRi'
            'NDQ1NTdmZSIsInRhc2siOiJraXR0cmlhbC01YmIuMSIsInYiOjF9'
        )
        principal = self.service.authenticate(alex)
        old_str_http_cursor = http_service.make_cursor(
            principal, project + '/' + task, {'kind': 'comment', 'limit': '1'}, 1,
            main_4aec_kind_string_x,
            key=self.service.cursor_key(),
        )
        replayed_str = self._history(alex, project, task, {
            'kind': 'comment', 'limit': 1, 'cursor': old_str_http_cursor,
        })
        self.assertEqual(409, replayed_str.status, replayed_str.data)
        self.assertIn('unavailable/expired; restart history', replayed_str.data['error']['message'])

        with self.assertRaisesRegex(http_service.HttpError, 'unavailable/expired; restart history'):
            http_service._unpack_history_cursor(
                main_4aec_kind_string_x, project, task, False, kind='comment',
            )

    def test_r5_default_paginated_response_differs_from_r3_only_in_next_cursor_and_docs_pinned(self):
        alex, project = self._setup_project()
        made = self.create_task(alex, project, 'd4 fixture', key='r5-d4-pin-01')
        self.assertEqual(201, made.status, made.data)
        task = made.data['id']
        state_file = self.canonical_root / 'canonical.json'
        data = json.loads(state_file.read_text(encoding='utf-8'))
        row = next(r for r in data['rows'] if r['id'] == task)
        row['created_at'] = row['updated_at'] = '2026-01-01T00:00:00Z'
        row['comments'] = [
            {'id': '1', 'text': 'ordinary-1', 'author': 'alex', 'created_at': '2026-01-01T00:00:01Z'},
            {'id': '2', 'text': 'ordinary-2', 'author': 'alex', 'created_at': '2026-01-01T00:00:02Z'},
        ]
        state_file.write_text(json.dumps(data), encoding='utf-8')

        # Pin (1): Exact bytes captured directly from r3 commit 3c470980 on this deterministic fixture.
        r3_limit1_body = (
            '{"items": [{"entry_id": "kittrial-5bb.1-c1", "kind": "comment", '
            '"timestamp": "2026-01-01T00:00:01Z", "author": {"text": "alex", "omitted_chars": 0}, '
            '"body": "ordinary-1", "body_offset": 0, "body_total_chars": 10, "continued": false, '
            '"user_name": null}], "total": 2, "activity_cursor": '
            '"eyJraW5kIjoiYWN0aXZpdHkiLCJwcm9qZWN0IjoiYWxwaGEiLCJzaGEyNTYiOiJlMmU0NzdkYjFmOWYxNjFjOTMx'
            'MDdiNzU3NzNmMjQ2MDQyYjQ3OWUxYWQ0Nzg5ODYwMDBhOWM4MDYyYzg0ODEwIiwidGFzayI6ImtpdHRyaWFsLTVi'
            'Yi4xIiwidiI6MX0", "next_cursor": '
            '"eyJiIjoiZjhkNjg0YWNmMDBlMDEzNiIsIm8iOjEsInMiOiJoUXVPUmpfQWZSbDlkeWo4dGVjbWR3IiwieCI6WyJ'
            '3SE0wS3F0QmtUWERKd3B4UW5qVl95akt6T1oxQ1RiN0hMNmRuYlJGVl80IiwxLDBdfQ", '
            '"order": "oldest-first", "kind": null, "truncated": false, "since_checkpoint": null, '
            '"checkpoint_author": null, "checkpoint_timestamp": null, "checkpoint_coverage": null, '
            '"unverified_entries": 0, "checkpoint_note": null}\n'
        ).encode('utf-8')
        r3_limit1_cursor = json.loads(r3_limit1_body.decode('utf-8'))['next_cursor']

        r3_kind_body = (
            '{"items": [{"entry_id": "kittrial-5bb.1-c1", "kind": "comment", '
            '"timestamp": "2026-01-01T00:00:01Z", "author": {"text": "alex", "omitted_chars": 0}, '
            '"body": "ordinary-1", "body_offset": 0, "body_total_chars": 10, "continued": false, '
            '"user_name": null}], "total": 2, "activity_cursor": '
            '"eyJraW5kIjoiYWN0aXZpdHkiLCJwcm9qZWN0IjoiYWxwaGEiLCJzaGEyNTYiOiJlMmU0NzdkYjFmOWYxNjFjOTMx'
            'MDdiNzU3NzNmMjQ2MDQyYjQ3OWUxYWQ0Nzg5ODYwMDBhOWM4MDYyYzg0ODEwIiwidGFzayI6ImtpdHRyaWFsLTVi'
            'Yi4xIiwidiI6MX0", "next_cursor": '
            '"eyJiIjoiZDU5Zjg4OTkzNmI5ZmU5MCIsIm8iOjEsInMiOiJVRE10T0hReTE3REplWFd4ay1HV3B3IiwieCI6WyJ'
            '3SE0wS3F0QmtUWERKd3B4UW5qVl95akt6T1oxQ1RiN0hMNmRuYlJGVl80IiwxLDBdfQ", '
            '"order": "oldest-first", "kind": "comment", "truncated": false, "since_checkpoint": null, '
            '"checkpoint_author": null, "checkpoint_timestamp": null, "checkpoint_coverage": null, '
            '"unverified_entries": 0, "checkpoint_note": null}\n'
        ).encode('utf-8')
        r3_kind_cursor = json.loads(r3_kind_body.decode('utf-8'))['next_cursor']

        with mock.patch.object(self.service, 'cursor_key', return_value='fixture-r5-d4-key'):
            r5_limit1 = self._history(alex, project, task, {'limit': 1})
            r5_kind = self._history(alex, project, task, {'kind': 'comment', 'limit': 1})
        self.assertEqual(200, r5_limit1.status, r5_limit1.data)
        self.assertEqual(200, r5_kind.status, r5_kind.data)
        self.assertTrue(r5_limit1.data.get('next_cursor'))
        self.assertTrue(r5_kind.data.get('next_cursor'))
        self.assertNotEqual(r3_limit1_cursor, r5_limit1.data['next_cursor'])
        self.assertNotEqual(r3_kind_cursor, r5_kind.data['next_cursor'])

        # Replacing ONLY the opaque next_cursor string makes r5 byte-identical to r3 (PM D4 Ruling (a)).
        self.assertEqual(
            r3_limit1_body,
            r5_limit1.body.replace(
                r5_limit1.data['next_cursor'].encode('utf-8'),
                r3_limit1_cursor.encode('utf-8'),
            ),
        )
        self.assertEqual(
            r3_kind_body,
            r5_kind.body.replace(
                r5_kind.data['next_cursor'].encode('utf-8'),
                r3_kind_cursor.encode('utf-8'),
            ),
        )

        # Pin (2): Real pre-r5 default cursors (3c470980 packed len 3/4/5 and 4aec2c8f kind=comment
        # string cursor) ALL get the documented 409 restart error against the live r5 snapshot.
        principal = self.service.authenticate(alex)
        r3_snap_b64 = 'wHM0KqtBkTXDJwpxQnjV_yjKzOZ1CTb7HL6dnbRFV_4'  # from 3c470980 above
        main_kind_str = (
            'eyJlbnRyeV9raW5kIjoiY29tbWVudCIsImluZGV4IjoxLCJraW5kIjoiaGlzdG9yeSIsIm9m'
            'ZnNldCI6MCwicHJvamVjdCI6ImFscGhhIiwic2luY2UiOm51bGwsInNuYXBzaG90IjoiYzA3'
            'MzM0MmFhYjQxOTEzNWMzMjcwYTcxNDI3OGQ1ZmYyOGNhY2NlNjc1MDkzNmZiMWNiZTlkOWRi'
            'NDQ1NTdmZSIsInRhc2siOiJraXR0cmlhbC01YmIuMSIsInYiOjF9'
        )
        pre_r5_cases = [
            ('r3_default_len3', {'limit': '1'}, [r3_snap_b64, 1, 0]),
            ('r3_default_scp_len4', {'limit': '1', 'since_checkpoint': 'true'}, [r3_snap_b64, 1, 0, '~c1']),
            ('r3_default_mcp_len5', {'limit': '1', 'since_my_checkpoint': 'true'}, [r3_snap_b64, 1, 0, None, True]),
            ('main_4aec_kind_string', {'kind': 'comment', 'limit': '1'}, main_kind_str),
        ]
        for label, query, old_x in pre_r5_cases:
            with self.subTest(case=label):
                old_cur = http_service.make_cursor(
                    principal, project + '/' + task, query, 1, old_x,
                    key=self.service.cursor_key(),
                )
                params = dict(query)
                params['cursor'] = old_cur
                resp = self._history(alex, project, task, params)
                self.assertEqual(409, resp.status, (label, resp.data))
                self.assertIn('unavailable/expired; restart history', resp.data['error']['message'])

        # Pin (3): API docs state that cursors are opaque and invalidated by rule-generation changes.
        http_doc = (ROOT / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8').lower()
        cli_doc = (ROOT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8').lower()
        for name, doc_text in (('HTTP_DEPLOYMENT.md', http_doc), ('CLI_CONTRACT.md', cli_doc)):
            self.assertTrue('opaque' in doc_text, '%s must state cursors are opaque' % name)
            self.assertTrue('rule-generation' in doc_text,
                            '%s must state cursors are invalidated by rule-generation changes' % name)

    def test_r5_canonical_overlong_comment_id_bounded_and_addressable(self):
        import briefing as briefing_mod
        alex, project, task = self._project_and_task('canonical overlong comment id')
        long_cid_a = 'c' * 500
        long_cid_b = ('c' * 499) + 'd'
        _seed_canonical_task(self.canonical_root, task, [
            {'id': long_cid_a, 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'body-long-a'},
            {'id': long_cid_b, 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'body-long-b'},
        ])
        page = self._history(alex, project, task, {'whole': 'true', 'limit': 10})
        self.assertEqual(200, page.status, page.data)
        self.assertEqual(2, len(page.data['items']))
        eid_a = page.data['items'][0]['entry_id']
        eid_b = page.data['items'][1]['entry_id']
        self.assertLessEqual(len(eid_a), briefing_mod.HISTORY_ENTRY_ID_MAX)
        self.assertLessEqual(len(eid_b), briefing_mod.HISTORY_ENTRY_ID_MAX)
        self.assertNotEqual(eid_a, eid_b)
        ra = self._entry(alex, project, task, eid_a)
        rb_resp = self._entry(alex, project, task, eid_b)
        self.assertEqual((200, 'body-long-a'), (ra.status, ra.data.get('entry', {}).get('body')))
        self.assertEqual((200, 'body-long-b'), (rb_resp.status, rb_resp.data.get('entry', {}).get('body')))

    # -- r6 fail-first pins (Canonical, rc-529r5.json) -----------------------
    def test_r6_canonical_pre_r4_packed_cursor_offset2_refused_409_not_500(self):
        # Kills o_packed_len3_check_removed by assertion FAIL (409 != 500):
        # a real pre-r4 3-element packed cursor [snap_b64, index, offset] whose
        # offset happens to equal HISTORY_SNAPSHOT_RULES_VERSION (2) must return
        # 409 restart error, never IndexError -> HTTP 500.
        alex, project, task = self._project_and_task('pre-r4 offset 2')
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '1', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'first-body'},
            {'id': '2', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'second-body'},
        ])
        p1 = self._history(alex, project, task, {'limit': 1})
        self.assertEqual(200, p1.status, p1.data)
        self.assertTrue(p1.data.get('next_cursor'))
        principal = self.service.authenticate(alex)
        live_state = http_service.read_cursor(
            principal, project + '/' + task, {'limit': '1'}, p1.data['next_cursor'],
            key=self.service.cursor_key(),
        )
        live_snap_b64 = live_state['x'][0]
        # Exact 3c470980 3-element packed shape with offset=2 (same int as rules_version=2).
        pre_r4_offset2 = http_service.make_cursor(
            principal, project + '/' + task, {'limit': '1'}, 1,
            [live_snap_b64, 1, 2],
            key=self.service.cursor_key(),
        )
        resp = self._history(alex, project, task, {'limit': 1, 'cursor': pre_r4_offset2})
        self.assertEqual(409, resp.status, resp.data)
        self.assertIn('unavailable/expired; restart history', resp.data['error']['message'])

    def test_r6_canonical_n3_default_keeps_short_ws_nul_sha_ids_and_bounds_overlong(self):
        # N3 ruling (activity.py:139): bound ONLY overlong (>512) comment IDs, leaving
        # <=512 whitespace, NUL and ~sha: IDs unchanged on default reads (exact base
        # 4aec2c8f bytes).
        import briefing as briefing_mod

        alex, project, task = self._project_and_task('n3 odd comment ids')
        overlong_cid = 'c' * 500
        _seed_canonical_task(self.canonical_root, task, [
            {'id': '7 ', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'ws-id'},
            {'id': 'a\x00b', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'nul-id'},
            {'id': 'x~sha:y', 'author': 'alex', 'created_at': '2026-02-01T00:00:03Z', 'text': 'sha-id'},
            {'id': overlong_cid, 'author': 'alex', 'created_at': '2026-02-01T00:00:04Z', 'text': 'overlong-id'},
            {'id': '3', 'author': 'alex', 'created_at': '2026-02-01T00:00:05Z', 'text': 'plain-id'},
        ])
        # Default /history read keeps <=512 ws, NUL and ~sha: IDs verbatim as on base 4aec2c8f.
        default_page = self._history(alex, project, task, {'limit': 20})
        self.assertEqual(200, default_page.status, default_page.data)
        by_body = {i['body']: i['entry_id'] for i in default_page.data['items']}
        self.assertEqual('%s-c7 ' % task, by_body['ws-id'])
        self.assertEqual('%s-ca\x00b' % task, by_body['nul-id'])
        self.assertEqual('%s-cx~sha:y' % task, by_body['sha-id'])
        self.assertEqual('%s-c3' % task, by_body['plain-id'])
        overlong_eid = by_body['overlong-id']
        self.assertLessEqual(len(overlong_eid), briefing_mod.HISTORY_ENTRY_ID_MAX)
        self.assertIn('~sha:', overlong_eid)
        got_overlong = self._entry(alex, project, task, overlong_eid)
        self.assertEqual((200, 'overlong-id'), (got_overlong.status, got_overlong.data.get('entry', {}).get('body')))
        # Opt-in canonical reads normalize ws, NUL and ~sha: IDs into the disjoint ~sha: range.
        import activity as activity_mod
        opt_in = self._history(alex, project, task, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, opt_in.status, opt_in.data)
        self.assertEqual([activity_mod.normalize_history_entry_id(by_body['ws-id']),
                          activity_mod.normalize_history_entry_id(by_body['nul-id']),
                          activity_mod.normalize_history_entry_id(by_body['sha-id'])],
                         [i['entry_id'] for i in opt_in.data['items'][:3]])

        # The bound function itself: only an ID longer than 512 moves to the hashed range.
        fn = activity_mod.history_comment_entry_id
        at_limit = 'x' * (512 - len(task) - 2)
        self.assertEqual('%s-c%s' % (task, at_limit), fn(task, at_limit))
        self.assertNotEqual('%s-c%s' % (task, at_limit + 'y'), fn(task, at_limit + 'y'))
        self.assertIn('~sha:', fn(task, at_limit + 'y'))
        self.assertLessEqual(len(fn(task, at_limit + 'y')), 512)
        self.assertEqual('%s-c7 ' % task, fn(task, '7 '))
        self.assertEqual('%s-c%s' % (task, 'a~sha:' + '0' * 64), fn(task, 'a~sha:' + '0' * 64))
        self.assertEqual(overlong_eid, fn(task, overlong_cid))

    def test_r6_canonical_n3_followon_and_waits_route_through_same_comment_id_fn(self):
        # N3 ruling: followon.py:388, waits.py:1100 and waits.py:1440 route through
        # the same comment entry-ID function as activity.py:139 so overlong IDs match.
        import activity as activity_mod
        import briefing as briefing_mod
        import followon as followon_mod
        import waits as waits_mod
        import test_waits as tw

        t0 = tw.BASE_NOW - timedelta(hours=5)

        with self.subTest(site='followon.py:388'):
            fo_cid = 'f' * 510
            fo_issue = {
                'id': 'trial-task', 'issue_type': 'task', 'title': 'Followon task',
                'comments': [{'id': fo_cid, 'author': 'coordinator',
                              'created_at': '2026-02-01T00:00:01Z', 'text': 'followon-body'}],
            }
            expected_fo_eid = activity_mod.build_entries([fo_issue])[0]['entry_id']
            got_fo_eid, got_fo_digest = followon_mod._entry_for(fo_issue, {'comment_id': fo_cid})
            self.assertEqual(expected_fo_eid, got_fo_eid)
            self.assertIsNotNone(got_fo_digest)
            self.assertEqual(64, len(got_fo_digest))

        with self.subTest(site='waits.py:1100'):
            q_cid = 'q' * 510
            q_row = tw.make_task('t-r6-q', tw.LANE_A, created_at=t0 - timedelta(hours=1))
            q_row['comments'].append(tw.make_comment(
                q_cid, 'Question for the coordinator: does N3 route waits.py:1100?', tw.LANE_A, t0,
            ))
            q_res = waits_mod.compute_waits(
                [q_row], now=tw.BASE_NOW, project=tw.PROJECT, registry=tw.default_reg(), operators=[tw.COORD],
            )
            self.assertEqual([('t-r6-q', 'question-comment', q_cid)],
                             [(w['task'], w['source'], w['origin_id']) for w in q_res['waits']])

        with self.subTest(site='waits.py:1440'):
            # A valid lane-state record names an anchor of at most lane_state.CHECKPOINT_LIMIT (128)
            # chars and a task id is at most 161 chars, so `<task>-c<cid>` at the lane-state fallback
            # is never overlong and this site cannot differ behaviourally. Its routing through the
            # same function is pinned on the source, as tests/test_old_interpreter.py does.
            import inspect
            import lane_state
            self.assertLessEqual(161 + 2 + lane_state.CHECKPOINT_LIMIT, briefing_mod.HISTORY_ENTRY_ID_MAX)
            source = inspect.getsource(waits_mod._task_episodes_and_waits)
            self.assertIn("e.get('entry_id') != history_comment_entry_id(task, cid)", source)
            self.assertNotIn("!= f'{task}-c{cid}'", source)

    def test_r7_canonical_c2_c3_optin_normalized_ids_and_no_lookup_strip_aliasing(self):
        # c2 + c3 + GO conditions 2 & 3:
        # - Default canonical /history keeps N3 raw spellings for <=512 IDs.
        # - Opt-in canonical /history (whole=true, order=, since=) and /history/entry normalize
        #   every entry ID through normalize_history_entry_id (whitespace, NUL, ~sha:, lone
        #   surrogates short or overlong, >512).
        # - Lookup /history/entry does NOT strip entry_id (trailing space -> 404, blank/NUL -> 400).
        # - Explicit whole=false alone (no order/since) stays on the default endpoint path (no new
        #   protocol flag) and lookup fails closed (404/400) for odd IDs rather than aliasing.
        import activity as activity_mod
        import briefing as briefing_mod

        # (E3a) Padded twin '7' vs '7 ', plus blank/NUL/trailing-space lookup guards.
        alex, project, t1 = self._project_and_task('r7 c2 padded twin')
        _seed_canonical_task(self.canonical_root, t1, [
            {'id': '7', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'BODY-SEVEN'},
            {'id': '7 ', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'BODY-SEVEN-PADDED'},
        ])
        raw_seven = '%s-c7' % t1
        raw_padded = '%s-c7 ' % t1
        norm_padded = activity_mod.normalize_history_entry_id(raw_padded)
        self.assertIn('~sha:', norm_padded)

        default_p = self._history(alex, project, t1, {'limit': 20})
        self.assertEqual(200, default_p.status, default_p.data)
        self.assertEqual([raw_seven, raw_padded], [i['entry_id'] for i in default_p.data['items']])

        for params, exp_ids in (
            ({'whole': 'true', 'limit': 20}, [raw_seven, norm_padded]),
            ({'order': 'oldest', 'limit': 20}, [raw_seven, norm_padded]),
            ({'order': 'newest', 'limit': 20}, [norm_padded, raw_seven]),
            ({'since': '2020-01-01T00:00:00Z', 'limit': 20}, [raw_seven, norm_padded]),
        ):
            with self.subTest(case='e3a', params=params):
                r = self._history(alex, project, t1, params)
                self.assertEqual(200, r.status, r.data)
                self.assertEqual(exp_ids, [i['entry_id'] for i in r.data['items']])

        for eid, exp_body in ((raw_seven, 'BODY-SEVEN'), (norm_padded, 'BODY-SEVEN-PADDED')):
            got = self._entry(alex, project, t1, eid)
            self.assertEqual((200, exp_body), (got.status, (got.data or {}).get('entry', {}).get('body')))
        # Lookup never strips: raw trailing space must answer 404, never 200 BODY-SEVEN.
        self.assertEqual(404, self._entry(alex, project, t1, raw_padded).status)
        self.assertEqual(400, self._entry(alex, project, t1, '').status)
        self.assertEqual(400, self._entry(alex, project, t1, '   ').status)
        self.assertEqual(400, self._entry(alex, project, t1, '%s-ca\x00b' % t1).status)

        # Explicit whole=false alone keeps N3 default spelling (no new endpoint flag); lookup of
        # the raw padded spelling fails closed with 404 (never returns BODY-SEVEN).
        wf = self._history(alex, project, t1, {'whole': 'false', 'limit': 20})
        self.assertEqual(200, wf.status, wf.data)
        self.assertEqual([raw_seven, raw_padded], [i['entry_id'] for i in wf.data['items']])
        self.assertEqual(404, self._entry(alex, project, t1, wf.data['items'][1]['entry_id']).status)

        # (E2b) NUL comment ID.
        t2 = self.create_task(alex, project, 'r7 c2 nul id', key='r7-c2-nul').data['id']
        _seed_canonical_task(self.canonical_root, t2, [
            {'id': 'a\x00b', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'BODY-NUL'},
        ])
        raw_nul = '%s-ca\x00b' % t2
        norm_nul = activity_mod.normalize_history_entry_id(raw_nul)
        self.assertNotIn('\x00', norm_nul)
        self.assertIn('~sha:', norm_nul)
        self.assertEqual([raw_nul], [i['entry_id'] for i in self._history(alex, project, t2, {'limit': 20}).data['items']])
        for params in (
            {'whole': 'true', 'limit': 20},
            {'order': 'oldest', 'limit': 20},
            {'order': 'newest', 'limit': 20},
            {'since': '2020-01-01T00:00:00Z', 'limit': 20},
        ):
            r = self._history(alex, project, t2, params)
            self.assertEqual(200, r.status, (params, r.data))
            self.assertEqual([norm_nul], [i['entry_id'] for i in r.data['items']])
        got_nul = self._entry(alex, project, t2, norm_nul)
        self.assertEqual((200, 'BODY-NUL'), (got_nul.status, (got_nul.data or {}).get('entry', {}).get('body')))
        wf_nul = self._history(alex, project, t2, {'whole': 'false', 'limit': 20})
        self.assertEqual(200, wf_nul.status, wf_nul.data)
        self.assertEqual([raw_nul], [i['entry_id'] for i in wf_nul.data['items']])
        self.assertEqual(400, self._entry(alex, project, t2, raw_nul).status)

        # (E2c/E3c) Overlong comment ID + short twin spelled like its hashed form -> 200 on all opt-in reads.
        t3 = self.create_task(alex, project, 'r7 c2 crafted twin', key='r7-c2-crafted').data['id']
        head3 = t3 + '-c'
        long_cid = 'L' * 600
        long_hashed = activity_mod.normalize_history_entry_id(head3 + long_cid)
        crafted_cid = long_hashed[len(head3):]
        self.assertLessEqual(len(head3 + crafted_cid), briefing_mod.HISTORY_ENTRY_ID_MAX)
        _seed_canonical_task(self.canonical_root, t3, [
            {'id': long_cid, 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'BODY-OVERLONG'},
            {'id': crafted_cid, 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'BODY-TWIN'},
        ])
        exp_crafted_id = activity_mod.normalize_history_entry_id(head3 + crafted_cid)
        self.assertNotEqual(long_hashed, exp_crafted_id)
        for params, exp_order in (
            ({'whole': 'true', 'limit': 20}, [long_hashed, exp_crafted_id]),
            ({'order': 'oldest', 'limit': 20}, [long_hashed, exp_crafted_id]),
            ({'order': 'newest', 'limit': 20}, [exp_crafted_id, long_hashed]),
            ({'since': '2020-01-01T00:00:00Z', 'limit': 20}, [long_hashed, exp_crafted_id]),
        ):
            with self.subTest(case='e3c', params=params):
                r = self._history(alex, project, t3, params)
                self.assertEqual(200, r.status, r.data)
                self.assertEqual(exp_order, [i['entry_id'] for i in r.data['items']])
        # Paged walk over the normalized snapshot succeeds cleanly.
        p1 = self._history(alex, project, t3, {'whole': 'true', 'limit': 1})
        self.assertEqual(200, p1.status, p1.data)
        self.assertIsNotNone(p1.data.get('next_cursor'))
        p2 = self._history(alex, project, t3, {'whole': 'true', 'limit': 1, 'cursor': p1.data['next_cursor']})
        self.assertEqual(200, p2.status, p2.data)
        self.assertEqual([long_hashed, exp_crafted_id],
                         [p1.data['items'][0]['entry_id'], p2.data['items'][0]['entry_id']])
        for eid, exp_body in ((long_hashed, 'BODY-OVERLONG'), (exp_crafted_id, 'BODY-TWIN')):
            got = self._entry(alex, project, t3, eid)
            self.assertEqual((200, exp_body), (got.status, (got.data or {}).get('entry', {}).get('body')))

        # (W4) N3 boundary at exact composed length 512 with trailing space stays verbatim (kills f_n3_bound_at_512_too).
        at_512_ws = 'L' * (briefing_mod.HISTORY_ENTRY_ID_MAX - len(t1) - 3) + ' '
        self.assertEqual(briefing_mod.HISTORY_ENTRY_ID_MAX, len('%s-c%s' % (t1, at_512_ws)))
        self.assertEqual('%s-c%s' % (t1, at_512_ws), activity_mod.history_comment_entry_id(t1, at_512_ws))

        # (E2d/E3d, c3) Short canonical lone-surrogate comment IDs (high U+D800 and low U+DC00).
        t4 = self.create_task(alex, project, 'r7 c3 short surrogate', key='r7-c3-surr').data['id']
        _seed_canonical_task(self.canonical_root, t4, [
            {'id': 'a\ud800', 'author': 'alex', 'created_at': '2026-02-01T00:00:01Z', 'text': 'BODY-SURR-HI'},
            {'id': 'a\udc00', 'author': 'alex', 'created_at': '2026-02-01T00:00:02Z', 'text': 'BODY-SURR-LO'},
        ])
        exp_hi = activity_mod.normalize_history_entry_id('%s-ca\ud800' % t4)
        exp_lo = activity_mod.normalize_history_entry_id('%s-ca\udc00' % t4)
        for raw_surr, exp_surr in (('%s-ca\ud800' % t4, exp_hi), ('%s-ca\udc00' % t4, exp_lo)):
            self.assertIn('~sha:', exp_surr, raw_surr)
            self.assertFalse(any('\ud800' <= ch <= '\udfff' for ch in exp_surr), exp_surr)
        self.assertNotEqual(exp_hi, exp_lo)
        for params, exp_order in (
            ({'whole': 'true', 'limit': 20}, [exp_hi, exp_lo]),
            ({'order': 'oldest', 'limit': 20}, [exp_hi, exp_lo]),
            ({'order': 'newest', 'limit': 20}, [exp_lo, exp_hi]),
            ({'since': '2020-01-01T00:00:00Z', 'limit': 20}, [exp_hi, exp_lo]),
        ):
            with self.subTest(case='e3d', params=params):
                r = self._history(alex, project, t4, params)
                self.assertEqual(200, r.status, r.data)
                got_ids = [i['entry_id'] for i in r.data['items']]
                self.assertEqual(exp_order, got_ids)
                for eid in got_ids:
                    self.assertIn('~sha:', eid)
                    self.assertFalse(any('\ud800' <= ch <= '\udfff' for ch in eid))
                    eid.encode('utf-8')
        for eid, exp_body in ((exp_hi, 'BODY-SURR-HI'), (exp_lo, 'BODY-SURR-LO')):
            got = self._entry(alex, project, t4, eid)
            self.assertEqual((200, exp_body), (got.status, (got.data or {}).get('entry', {}).get('body')))


class InMemoryHistoryReads529Tests(test_http_agents.AgentHarness):
    """InMemoryBackend: ordering, since=, whole=, entry IDs, trim safety, and wait markers."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.project = self.create_project(self.admin, 'Mem529')
        made = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                            {'title': 'mem task'}, token=self.admin, key='m529-task-1')
        self.assertEqual(201, made.status, made.data)
        self.task = made.data['id']

    def _history(self, token, params=None, task=None, project=None):
        qs = ('?' + urlencode(params)) if params else ''
        return self.request('GET', '/v1/projects/%s/tasks/%s/history%s'
                            % (project or self.project, task or self.task, qs), token=token)

    def _entry(self, token, entry_id, task=None, project=None):
        qs = '?' + urlencode({'entry_id': entry_id})
        return self.request('GET', '/v1/projects/%s/tasks/%s/history/entry%s'
                            % (project or self.project, task or self.task, qs), token=token)

    def test_inmemory_330_entries_order_since_whole_and_cursor_swaps(self):
        base = datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
        events = self.backend.state['events']
        task_obj = self.backend.state['tasks'][self.task]
        for i in range(330):
            ts = (base + timedelta(seconds=i)).isoformat().replace('+00:00', 'Z')
            cid = 'comment_%04d' % (i + 1)
            text = 'mem-entry-%03d' % (i + 1)
            task_obj.setdefault('comments', []).append({
                'id': cid, 'issue_id': self.task, 'author': 'admin',
                'text': text, 'created_at': ts,
            })
            events.append({
                'time': ts, 'project': self.project, 'task': self.task,
                'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': text,
            })

        # Newest-first + since= + whole=true.
        cutoff = (base + timedelta(seconds=320)).isoformat().replace('+00:00', 'Z')
        p1 = self._history(self.admin, {'order': 'newest', 'since': cutoff, 'limit': 4, 'whole': 'true', 'kind': 'comment'})
        self.assertEqual(200, p1.status, p1.data)
        self.assertEqual(10, p1.data['total'])
        self.assertEqual('newest-first', p1.data['order'])
        self.assertEqual(cutoff, p1.data['since'])
        self.assertTrue(p1.data['since_inclusive'])
        self.assertTrue(p1.data['whole'])
        self.assertEqual(['mem-entry-330', 'mem-entry-329', 'mem-entry-328', 'mem-entry-327'],
                         [i['body'] for i in p1.data['items']])
        self.assertEqual(p1.data['items'][0]['body'], p1.data['items'][0]['text'])
        self.assertEqual(sha256_utf8('mem-entry-330'), p1.data['items'][0]['body_sha256'])
        self.assertIsNotNone(p1.data['next_cursor'])

        # Cursor swap to oldest must be refused (409).
        swapped = self._history(self.admin, {
            'order': 'oldest', 'since': cutoff, 'limit': 4, 'whole': 'true',
            'kind': 'comment', 'cursor': p1.data['next_cursor'],
        })
        self.assertEqual(409, swapped.status, swapped.data)

        # Continuing with matching selectors walks all 10 cleanly.
        collected = [i['body'] for i in p1.data['items']]
        cur = p1.data['next_cursor']
        while cur:
            nxt = self._history(self.admin, {
                'order': 'newest', 'since': cutoff, 'limit': 4, 'whole': 'true',
                'kind': 'comment', 'cursor': cur,
            })
            self.assertEqual(200, nxt.status, nxt.data)
            collected.extend(i['body'] for i in nxt.data['items'])
            cur = nxt.data['next_cursor']
        self.assertEqual(['mem-entry-%03d' % n for n in range(330, 320, -1)], collected)

    def test_inmemory_entry_ids_priority_explicit_comment_and_event(self):
        # 1. Native comment via HTTP POST -> gets <task>-c<comment_id> and preserves text-only receipt
        posted = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'hello-native-comment'}, token=self.admin, key='m529-comment-01')
        self.assertEqual(201, posted.status, posted.data)
        self.assertEqual('hello-native-comment', posted.data['comment']['text'])
        self.assertNotIn('body', posted.data['comment'])
        self.assertIn('server_time', posted.data)
        cid = posted.data['comment']['id']

        # 2. Explicit entry_id on a fixture event -> seq-bound variant ID (c1)
        import activity as activity_mod
        explicit_seq = int(self.backend.state.get('events_trimmed') or 0) + len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2026-03-01T00:05:00Z', 'project': self.project, 'task': self.task,
            'action': 'custom', 'user_id': 'u_admin', 'actor': 'admin',
            'detail': 'explicit-detail', 'entry_id': 'explicit-id-42',
        })
        explicit_id = activity_mod.history_entry_id_variant('explicit-id-42', explicit_seq)
        # 3. Older event-only comment with no task['comments'] record -> gets <task>-e<index>
        ev_idx = len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2026-03-01T00:06:00Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
            'detail': 'legacy-event-only-comment',
        })

        # Ensure stored event dicts were NOT mutated with new keys.
        snapshot_keys = [set(e.keys()) for e in self.backend.state['events']]

        whole = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        ids = {item['entry_id']: item for item in whole.data['items']}
        self.assertIn('%s-c%s' % (self.task, cid), ids)
        self.assertIn(explicit_id, ids)
        self.assertIn('%s-e%d' % (self.task, ev_idx), ids)
        self.assertEqual(snapshot_keys, [set(e.keys()) for e in self.backend.state['events']])

        # Each of the 3 IDs is directly fetchable via /history/entry.
        for eid, expected_body in (
            ('%s-c%s' % (self.task, cid), 'hello-native-comment'),
            (explicit_id, 'explicit-detail'),
            ('%s-e%d' % (self.task, ev_idx), 'legacy-event-only-comment'),
        ):
            r = self._entry(self.admin, eid)
            self.assertEqual(200, r.status, (eid, r.data))
            self.assertEqual(expected_body, r.data['entry']['body'])
            self.assertEqual(expected_body, r.data['entry']['text'])
            self.assertEqual(sha256_utf8(expected_body), r.data['entry']['body_sha256'])

    def test_inmemory_after_5000_event_trim_previously_read_id_returns_same_entry_or_404_never_different_entry(self):
        # Seed two event-only entries on our task: one early (will be evicted) and one late (will survive).
        early_idx = len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2026-03-01T00:00:01Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
            'detail': 'early-evicted-body',
        })
        # Fill 4500 filler events on another task so early_idx is near front.
        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'filler'}, token=self.admin, key='m529-filler').data['id']
        for i in range(4500):
            self.backend.state['events'].append({
                'time': '2026-03-01T00:01:00Z', 'project': self.project, 'task': other,
                'action': 'task-updated', 'user_id': 'u_admin', 'actor': 'admin',
                'detail': 'filler-%d' % i,
            })
        late_idx = len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2026-03-01T00:02:00Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
            'detail': 'late-surviving-body',
        })

        early_id = '%s-e%d' % (self.task, early_idx)
        late_id = '%s-e%d' % (self.task, late_idx)

        # Before trim, both IDs return their exact entries.
        self.assertEqual('early-evicted-body', self._entry(self.admin, early_id).data['entry']['body'])
        self.assertEqual('late-surviving-body', self._entry(self.admin, late_id).data['entry']['body'])

        # Push > 600 real _event() writes to trigger the 5000-entry trim in _event().
        principal = self.service.authenticate(self.admin)
        for i in range(600):
            self.backend._event(self.project, other, 'task-updated', principal)
        self.assertEqual(5000, len(self.backend.state['events']))

        # After trim: evicted early_id MUST return 404 (NEVER a shifted different entry!).
        evicted_resp = self._entry(self.admin, early_id)
        self.assertEqual(404, evicted_resp.status, evicted_resp.data)

        # Surviving late_id MUST return the EXACT SAME entry (or 404, never a different one).
        surviving_resp = self._entry(self.admin, late_id)
        self.assertEqual(200, surviving_resp.status, surviving_resp.data)
        self.assertEqual('late-surviving-body', surviving_resp.data['entry']['body'])

    def test_inmemory_wait_marker_ids_before_trim_unchanged(self):
        task_obj = self.backend.state['tasks'][self.task]
        task_obj['assignee'] = 'worker-a'
        other_idx = len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2099-03-01T00:00:05Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'ping',
        })
        marker_before = self.backend._wait_activity_marker(task_obj)
        self.assertTrue(marker_before.startswith('%s-e%d:' % (self.task, other_idx)), marker_before)

        # Reading whole=true and /history/entry must not alter the wait marker or event dict keys.
        r_whole = self._history(self.admin, {'whole': 'true', 'limit': 10})
        self.assertEqual(200, r_whole.status, r_whole.data)
        r_entry = self._entry(self.admin, '%s-e%d' % (self.task, other_idx))
        self.assertEqual(200, r_entry.status, r_entry.data)
        self.assertEqual(marker_before, self.backend._wait_activity_marker(task_obj))
        self.assertNotIn('entry_id', self.backend.state['events'][other_idx])

        # Default /v1/agents/me/wait payload and fingerprint are unchanged and carry no opt-in history keys.
        made_agent = self.request('POST', '/v1/agents',
                                  {'name': 'WaitBot', 'working_directory': '/tmp/waitbot',
                                   'projects': [self.project]},
                                  token=self.admin, key='m529-wait-agent-01')
        self.assertEqual(201, made_agent.status, made_agent.data)
        secret = made_agent.data['credential']['secret']
        wait1 = self.request('GET', '/v1/agents/me/wait?timeout=0', token=secret)
        self.assertEqual(200, wait1.status, wait1.data)
        self._history(self.admin, {'order': 'newest', 'whole': 'true', 'limit': 10})
        self._entry(self.admin, '%s-e%d' % (self.task, other_idx))
        wait2 = self.request('GET', '/v1/agents/me/wait?timeout=0', token=secret)
        self.assertEqual(200, wait2.status, wait2.data)
        self.assertEqual(wait1.data.get('fingerprint'), wait2.data.get('fingerprint'))
        self.assertNotIn('history_capabilities', json.dumps(wait2.data))
        self.assertNotIn('body_sha256', json.dumps(wait2.data))

    def test_inmemory_reserved_comment_hidden_from_whole_and_entry_lookup(self):
        ev_idx = len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2026-03-01T00:00:10Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
            'detail': 'Kind: reference-entry-v1\n{"key": "hidden.ref"}',
        })
        r = self._entry(self.admin, '%s-e%d' % (self.task, ev_idx))
        self.assertEqual(404, r.status, r.data)
        w = self._history(self.admin, {'whole': 'true', 'limit': 50})
        self.assertEqual(200, w.status, w.data)
        self.assertNotIn('%s-e%d' % (self.task, ev_idx), [i['entry_id'] for i in w.data['items']])

    def test_inmemory_entry_lookup_wrong_project_refused_404_even_for_member_of_both_projects(self):
        project_b = self.create_project(self.admin, 'Mem529-Other')
        posted = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'scoped-to-project-a'}, token=self.admin, key='m529-proj-scope-1')
        self.assertEqual(201, posted.status, posted.data)
        eid = '%s-c%s' % (self.task, posted.data['comment']['id'])
        self.assertEqual(200, self._entry(self.admin, eid, project=self.project).status)
        wrong = self._entry(self.admin, eid, project=project_b)
        self.assertEqual(404, wrong.status, wrong.data)

    # -- r3 fail-first pins (InMemoryBackend) ---------------------------------
    def test_r3_inmemory_legacy_detailless_reserved_comment_event_suppressed_404(self):
        task_obj = self.backend.state['tasks'][self.task]
        ts = '2026-03-01T00:10:00Z'
        task_obj.setdefault('comments', []).append({
            'id': 'comment_res01', 'issue_id': self.task, 'author': 'admin',
            'text': 'Kind: reference-entry-v1\n{"key": "legacy.secret"}', 'created_at': ts,
        })
        ev_idx = len(self.backend.state['events'])
        # Detail-less comment event (as written by legacy CLI `comments add`).
        self.backend.state['events'].append({
            'time': ts, 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
        })
        r_e = self._entry(self.admin, '%s-e%d' % (self.task, ev_idx))
        self.assertEqual(404, r_e.status, r_e.data)
        r_c = self._entry(self.admin, '%s-ccomment_res01' % self.task)
        self.assertEqual(404, r_c.status, r_c.data)
        whole = self._history(self.admin, {'whole': 'true', 'limit': 50})
        self.assertEqual(200, whole.status, whole.data)
        self.assertNotIn('%s-e%d' % (self.task, ev_idx), [i['entry_id'] for i in whole.data['items']])

    def test_r3_inmemory_anchor_flip_between_gate_and_snapshot_refused_404(self):
        posted = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'pre-flip-mem'}, token=self.admin, key='m529-r3-flip-01')
        self.assertEqual(201, posted.status, posted.data)
        eid = '%s-c%s' % (self.task, posted.data['comment']['id'])
        task_obj = self.backend.state['tasks'][self.task]
        task_obj['labels'] = ['reference']
        self.assertEqual(200, self._entry(self.admin, eid).status)

        real_get_task = self.backend.get_task
        flipped = [False]

        def get_task_then_flip(pid, tid):
            row = real_get_task(pid, tid)
            pre_flip = dict(row, comments=list(row.get('comments') or []))
            if tid == self.task and not flipped[0]:
                flipped[0] = True
                task_obj.setdefault('comments', []).append({
                    'id': 'comment_anchor_flip', 'issue_id': self.task, 'author': 'admin',
                    'text': 'Kind: reference-entry-v1\n{"key": "mem.anchor"}',
                    'created_at': '2026-03-01T00:20:00Z',
                })
                task_obj['status'] = 'closed'
            return pre_flip

        with mock.patch.object(self.backend, 'get_task', side_effect=get_task_then_flip):
            resp = self._entry(self.admin, eid)
        self.assertEqual(404, resp.status, resp.data)

    def test_r3_inmemory_duplicate_text_same_author_comment_ids_after_trim(self):
        # Two identical-text comments by the same author; c1 is evicted by a >5000 trim while c2 survives.
        p1 = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                          {'text': 'duplicate-body'}, token=self.admin, key='m529-dup-trim-1')
        self.assertEqual(201, p1.status, p1.data)
        cid1 = p1.data['comment']['id']

        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'dup-filler'}, token=self.admin, key='m529-dup-filler').data['id']
        principal = self.service.authenticate(self.admin)
        for _ in range(4500):
            self.backend._event(self.project, other, 'task-updated', principal)

        p2 = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                          {'text': 'duplicate-body'}, token=self.admin, key='m529-dup-trim-2')
        self.assertEqual(201, p2.status, p2.data)
        cid2 = p2.data['comment']['id']

        id1 = '%s-c%s' % (self.task, cid1)
        id2 = '%s-c%s' % (self.task, cid2)
        self.assertEqual(200, self._entry(self.admin, id1).status)
        self.assertEqual(200, self._entry(self.admin, id2).status)

        # Push > 600 more events so c1's event is trimmed out while c2's event survives.
        for _ in range(600):
            self.backend._event(self.project, other, 'task-updated', principal)
        self.assertEqual(5000, len(self.backend.state['events']))

        # c1 MUST be 404 (never return c2!), and c2 MUST still return c2!
        r1 = self._entry(self.admin, id1)
        self.assertEqual(404, r1.status, r1.data)
        r2 = self._entry(self.admin, id2)
        self.assertEqual(200, r2.status, r2.data)
        self.assertEqual(id2, r2.data['entry_id'])
        self.assertEqual('duplicate-body', r2.data['entry']['body'])

    def test_r3_inmemory_trim_read_consistency_under_writer_lock(self):
        # Scheduled interleaving: if _task_history_entries reads events_trimmed and events outside
        # self.service.store.lock, an append+trim between them causes T-e0 to return event-1!
        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'lock-filler'}, token=self.admin, key='m529-lock-filler').data['id']
        # Seed exactly 5000 events with event-0 and event-1 on self.task at indices 0 and 1.
        self.backend.state['events'] = [
            {'time': '2026-03-01T00:00:00Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'event-0'},
            {'time': '2026-03-01T00:00:01Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'event-1'},
        ] + [
            {'time': '2026-03-01T00:00:02Z', 'project': self.project, 'task': other,
             'action': 'task-updated', 'user_id': 'u_admin', 'actor': 'admin'}
            for _ in range(4998)
        ]
        self.backend.state['events_trimmed'] = 0
        principal = self.service.authenticate(self.admin)

        # Wrap state.get so on the read of 'events_trimmed', a background thread attempts
        # an append+trim under self.service.store.lock. With the reader holding store.lock,
        # the writer must wait until the snapshot finishes, so T-e0 NEVER returns event-1.
        real_state = self.backend.state
        writer_started = threading.Event()
        writer_finished = threading.Event()
        triggered = [False]

        def concurrent_trim():
            writer_started.set()
            with self.service.store.lock:
                self.backend._event(self.project, other, 'task-updated', principal)
            writer_finished.set()

        class InterleavingDict(dict):
            def get(self, key, default=None):
                val = super().get(key, default)
                if key == 'events_trimmed' and not triggered[0]:
                    triggered[0] = True
                    t = threading.Thread(target=concurrent_trim, daemon=True)
                    t.start()
                    writer_started.wait(timeout=2)
                    # Give an unlocked writer time to race in and trim events[0] if reader holds no lock.
                    writer_finished.wait(timeout=0.05)
                return val

        self.service.state['canonical'] = InterleavingDict(real_state)
        try:
            res = self.backend.task_history_entry(self.project, self.task, '%s-e0' % self.task)
        finally:
            writer_finished.wait(timeout=5)
            self.service.state['canonical'] = dict(self.service.state['canonical'])

        # T-e0 must NEVER return event-1 (must be either event-0 before trim or not found after trim).
        if res.get('found'):
            self.assertEqual('event-0', res['entry']['body'])
        else:
            self.assertFalse(res['found'])

    def test_r3_inmemory_fragmented_legacy_entries_reassembled_and_order_preserved(self):
        import activity as activity_mod
        events = [e for e in self.backend.state['events']
                  if not (e.get('project') == self.project and e.get('task') == self.task)]
        e10_seq = None
        for n in range(12):
            if n == 10:
                e10_seq = int(self.backend.state.get('events_trimmed') or 0) + len(events)
                for frag_idx, text in enumerate(('part-0-', 'part-1-', 'part-2')):
                    events.append({'time': '2026-02-01T00:00:10Z', 'project': self.project, 'task': self.task,
                                   'action': 'note-010', 'entry_id': 'e-10', 'body': text,
                                   'body_offset': frag_idx * 7, 'continued': frag_idx < 2,
                                   'user_id': None, 'actor': 'alex'})
            else:
                events.append({'time': '2026-02-01T00:00:%02dZ' % n, 'project': self.project, 'task': self.task,
                               'action': 'note-%03d' % n, 'entry_id': 'e-%d' % n, 'body': 'body-%d' % n,
                               'body_offset': 0, 'continued': False, 'user_id': None, 'actor': 'alex'})
        self.backend.state['events'] = events
        e10_id = activity_mod.history_entry_id_variant('e-10', e10_seq)

        # Whole mode assembles e-10 into ONE logical entry with exact body and SHA-256.
        whole = self._history(self.admin, {'order': 'newest', 'whole': 'true', 'limit': 5})
        self.assertEqual(200, whole.status, whole.data)
        self.assertEqual(12, whole.data['total'])
        e10 = next(i for i in whole.data['items'] if i['entry_id'] == e10_id)
        self.assertEqual('part-0-part-1-part-2', e10['body'])
        self.assertEqual('part-0-part-1-part-2', e10['text'])
        self.assertEqual(20, e10['body_bytes'])
        self.assertEqual(sha256_utf8('part-0-part-1-part-2'), e10['body_sha256'])
        self.assertEqual(1, sum(1 for i in whole.data['items'] if i['entry_id'] == e10_id))

        # Entry lookup hashes the assembled whole body, not the action name.
        one = self._entry(self.admin, e10_id)
        self.assertEqual(200, one.status, one.data)
        self.assertEqual('part-0-part-1-part-2', one.data['entry']['body'])
        self.assertEqual(sha256_utf8('part-0-part-1-part-2'), one.data['entry']['body_sha256'])

        # Non-whole opt-in newest-first keeps fragments of e-10 in [0, 7, 14] body order.
        non_whole = self._history(self.admin, {'order': 'newest', 'limit': 3})
        self.assertEqual(200, non_whole.status, non_whole.data)
        frags = [i for i in non_whole.data['items'] if i.get('entry_id') == e10_id]
        self.assertEqual([0, 7, 14], [f['body_offset'] for f in frags])
        self.assertEqual(['part-0-', 'part-1-', 'part-2'], [f['body'] for f in frags])

    # -- r4 fail-first pins (InMemoryBackend) ---------------------------------
    def test_r4_inmemory_comment_index_survives_store_reload_and_prunes(self):
        import http_auth
        # 1. Ordinary posted comment.
        posted = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'persisted-ordinary'}, token=self.admin, key='m529-r4-reload-1')
        self.assertEqual(201, posted.status, posted.data)
        ord_eid = '%s-c%s' % (self.task, posted.data['comment']['id'])

        # 2. Detail-less mapped ordinary comment (files-path / CLI comments add shape).
        principal = self.service.authenticate(self.admin)
        task_obj = self.backend.state['tasks'][self.task]
        files_rec = dict(id='comment_r4_files', issue_id=self.task, author='admin',
                         text='Kind: task-file-v1\n{"path": "a.txt"}', created_at='2026-03-01T00:00:01Z')
        task_obj.setdefault('comments', []).append(files_rec)
        self.backend._event(self.project, self.task, 'comment', principal, 'admin', comment_id=files_rec['id'])
        files_eid = '%s-c%s' % (self.task, files_rec['id'])

        # 3. Detail-less mapped reserved comment.
        res_rec = dict(id='comment_r4_reserved', issue_id=self.task, author='admin',
                       text='Kind: reference-entry-v1\n{"key": "reload.secret"}', created_at='2026-03-01T00:00:02Z')
        task_obj.setdefault('comments', []).append(res_rec)
        res_ev_seq = int(self.backend.state.get('events_trimmed') or 0) + len(self.backend.state['events'])
        self.backend._event(self.project, self.task, 'comment', principal, 'admin', comment_id=res_rec['id'])
        res_ev_eid = '%s-e%d' % (self.task, res_ev_seq)
        res_c_eid = '%s-c%s' % (self.task, res_rec['id'])

        self.assertEqual('persisted-ordinary',
                         self.backend.task_history_entry(self.project, self.task, ord_eid)['entry']['body'])
        self.assertEqual(files_rec['text'],
                         self.backend.task_history_entry(self.project, self.task, files_eid)['entry']['body'])
        self.assertFalse(self.backend.task_history_entry(self.project, self.task, res_ev_eid)['found'])
        self.assertFalse(self.backend.task_history_entry(self.project, self.task, res_c_eid)['found'])

        # Persist state.json and open a brand-new Store + Service + InProcessBackend.
        self.store.save()
        reloaded_store = http_auth.Store(self.tmp_path / 'state.json')
        reloaded_service = http_auth.Service(reloaded_store, public_url='https://office.example.invalid')
        reloaded = http_service.InProcessBackend(reloaded_service)

        r_ord = reloaded.task_history_entry(self.project, self.task, ord_eid)
        self.assertTrue(r_ord['found'], r_ord)
        self.assertEqual('persisted-ordinary', r_ord['entry']['body'])

        r_files = reloaded.task_history_entry(self.project, self.task, files_eid)
        self.assertTrue(r_files['found'], r_files)
        self.assertEqual(files_rec['text'], r_files['entry']['body'])

        # Reserved mapped detail-less event MUST stay suppressed after reload.
        self.assertFalse(reloaded.task_history_entry(self.project, self.task, res_ev_eid)['found'])
        self.assertFalse(reloaded.task_history_entry(self.project, self.task, res_c_eid)['found'])
        whole_after = reloaded.task_history(self.project, self.task, 50, 0, whole=True)
        self.assertNotIn(res_ev_eid, [i['entry_id'] for i in whole_after['items']])
        self.assertNotIn(res_c_eid, [i['entry_id'] for i in whole_after['items']])

        # Pushing >5000 events after reload MUST prune reloaded string keys from event_comment_ids.
        reloaded_p = reloaded_service.authenticate(self.admin)
        for _ in range(5010):
            reloaded._event(self.project, None, 'task-updated', reloaded_p)
        trimmed = int(reloaded.state.get('events_trimmed') or 0)
        self.assertGreater(trimmed, res_ev_seq)
        remaining_keys = list((reloaded.state.get('event_comment_ids') or {}).keys())
        self.assertEqual([], remaining_keys, 'stale reloaded keys were not pruned: %r' % remaining_keys)

    def test_r4_inmemory_unresolved_detailless_and_fragmented_reserved_suppressed_404(self):
        task_obj = self.backend.state['tasks'][self.task]
        # Case A: detail-less reserved comment event whose event time differs from comment created_at by 1s.
        task_obj.setdefault('comments', []).append({
            'id': 'comment_skew_res', 'issue_id': self.task, 'author': 'admin',
            'text': 'Kind: reference-entry-v1\n{"key": "skew.secret"}',
            'created_at': '2026-03-01T00:10:00Z',
        })
        ev_idx = len(self.backend.state['events'])
        self.backend.state['events'].append({
            'time': '2026-03-01T00:10:01Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
        })
        # Case B: fragmented comment whose assembled body is a reserved record comment (split mid-prefix).
        self.backend.state['events'].extend([
            {'time': '2026-03-01T00:11:00Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'entry_id': 'frag-res-1', 'body': 'Kind: ',
             'body_offset': 0, 'continued': True, 'user_id': 'u_admin', 'actor': 'admin'},
            {'time': '2026-03-01T00:11:00Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'entry_id': 'frag-res-1',
             'body': 'reference-entry-v1\n{"key": "frag.secret"}',
             'body_offset': 6, 'continued': False, 'user_id': 'u_admin', 'actor': 'admin'},
        ])

        self.assertEqual(404, self._entry(self.admin, '%s-e%d' % (self.task, ev_idx)).status)
        self.assertEqual(404, self._entry(self.admin, '%s-ccomment_skew_res' % self.task).status)
        self.assertEqual(404, self._entry(self.admin, 'frag-res-1').status)

        whole = self._history(self.admin, {'whole': 'true', 'limit': 50})
        self.assertEqual(200, whole.status, whole.data)
        ids = [i['entry_id'] for i in whole.data['items']]
        self.assertNotIn('%s-e%d' % (self.task, ev_idx), ids)
        self.assertNotIn('frag-res-1', ids)

    def test_r4_inmemory_trim_splitting_fragment_group_returns_404_never_partial_body(self):
        import activity as activity_mod
        events = self.backend.state['events']
        events[:] = [
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:00Z', 'entry_id': 'frag-split', 'body': body,
             'body_offset': i, 'continued': i == 0}
            for i, body in enumerate(('A', 'B'))
        ]
        events.extend(
            {'project': self.project, 'task': 'other', 'action': 'note'}
            for _ in range(4998)
        )
        frag_id = activity_mod.history_entry_id_variant('frag-split', 0)
        before = self._entry(self.admin, frag_id)
        self.assertEqual(200, before.status, before.data)
        self.assertEqual('AB', before.data['entry']['body'])
        self.assertEqual(sha256_utf8('AB'), before.data['entry']['body_sha256'])

        # One append trims index 0 (fragment 'A'), leaving only fragment 'B' (body_offset=1).
        principal = self.service.authenticate(self.admin)
        self.backend._event(self.project, None, 'note', principal)

        after = self._entry(self.admin, frag_id)
        self.assertEqual(404, after.status, after.data)
        whole = self._history(self.admin, {'whole': 'true', 'limit': 50})
        self.assertEqual(200, whole.status, whole.data)
        self.assertNotIn(frag_id, [i['entry_id'] for i in whole.data['items']])

    def test_r4_inmemory_overlong_explicit_legacy_entry_id_bounded_and_addressable(self):
        import briefing as briefing_mod
        eid_a = ('e' * 512) + '1'
        eid_b = ('e' * 512) + '2'
        self.backend.state['events'][:] = [
            {'entry_id': eid_a, 'action': 'comment', 'detail': 'body-one',
             'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
            {'entry_id': eid_b, 'action': 'comment', 'detail': 'body-two',
             'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
        ]
        page = self._history(self.admin, {'whole': 'true', 'limit': 10})
        self.assertEqual(200, page.status, page.data)
        self.assertEqual(2, len(page.data['items']))
        out_a, out_b = page.data['items'][0]['entry_id'], page.data['items'][1]['entry_id']
        self.assertLessEqual(len(out_a), briefing_mod.HISTORY_ENTRY_ID_MAX)
        self.assertLessEqual(len(out_b), briefing_mod.HISTORY_ENTRY_ID_MAX)
        self.assertNotEqual(out_a, out_b)

        r_a = self._entry(self.admin, out_a)
        self.assertEqual(200, r_a.status, r_a.data)
        self.assertEqual('body-one', r_a.data['entry']['body'])
        self.assertEqual(sha256_utf8('body-one'), r_a.data['entry']['body_sha256'])

        r_b = self._entry(self.admin, out_b)
        self.assertEqual(200, r_b.status, r_b.data)
        self.assertEqual('body-two', r_b.data['entry']['body'])
        self.assertEqual(sha256_utf8('body-two'), r_b.data['entry']['body_sha256'])

    def test_r4_inmemory_default_event_clock_uses_separate_tick_like_main(self):
        ticks = iter([1797100000.0, 1797100001.0])
        principal = self.service.authenticate(self.admin)
        with mock.patch.object(self.service, '_now', side_effect=lambda: next(ticks)):
            receipt = self.backend._task_comment(principal, self.project,
                                                 {'task_id': self.task, 'text': 'clock-tick-body'})
        ev = self.backend.state['events'][-1]
        task_obj = self.backend.state['tasks'][self.task]
        # Comment gets tick 1 (:40Z); raw event & task updated_at get tick 2 (:41Z), matching main.
        self.assertEqual('2026-12-12T18:26:40Z', receipt['created_at'])
        self.assertEqual('2026-12-12T18:26:41Z', ev['time'])
        self.assertEqual('2026-12-12T18:26:41Z', task_obj['updated_at'])
        # Side index still resolves the exact -c<id> despite the 1s clock difference.
        cid_eid = '%s-c%s' % (self.task, receipt['id'])
        found = self._entry(self.admin, cid_eid)
        self.assertEqual(200, found.status, found.data)
        self.assertEqual('clock-tick-body', found.data['entry']['body'])

    def test_r4_inmemory_same_second_duplicate_comments_after_trim_uses_cid_map(self):
        # Two identical-text comments by the same author in the EXACT SAME second:
        # after trimming c1, only the side index (`event_comment_ids`) can preserve c2's -c id.
        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'same-sec-filler'}, token=self.admin, key='m529-r4-samesec-f').data['id']
        principal = self.service.authenticate(self.admin)
        with mock.patch.object(self.service, '_now', return_value=1797100000.0):
            p1 = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'same-second-dup'}, token=self.admin, key='m529-r4-samesec-1')
            self.assertEqual(201, p1.status, p1.data)
            cid1 = p1.data['comment']['id']
            for _ in range(4500):
                self.backend._event(self.project, other, 'task-updated', principal)
            p2 = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'same-second-dup'}, token=self.admin, key='m529-r4-samesec-2')
            self.assertEqual(201, p2.status, p2.data)
            cid2 = p2.data['comment']['id']
            self.assertEqual(p1.data['comment']['created_at'], p2.data['comment']['created_at'])
            for _ in range(600):
                self.backend._event(self.project, other, 'task-updated', principal)

        id1 = '%s-c%s' % (self.task, cid1)
        id2 = '%s-c%s' % (self.task, cid2)
        self.assertEqual(404, self._entry(self.admin, id1).status)
        r2 = self._entry(self.admin, id2)
        self.assertEqual(200, r2.status, r2.data)
        self.assertEqual(id2, r2.data['entry_id'])
        self.assertEqual('same-second-dup', r2.data['entry']['body'])

    def test_r4_inmemory_unmapped_legacy_duplicate_comments_after_trim_uses_time_fallback(self):
        # Unmapped legacy state (no event_comment_ids) with two duplicate-text comments at
        # distinct seconds after a trim: only the timestamp check in the fallback separates c2 from evicted c1.
        task_obj = self.backend.state['tasks'][self.task]
        task_obj['comments'] = [
            {'id': 'legacy_c1', 'issue_id': self.task, 'author': 'admin',
             'text': 'legacy-dup', 'created_at': '2026-03-01T00:00:01Z'},
            {'id': 'legacy_c2', 'issue_id': self.task, 'author': 'admin',
             'text': 'legacy-dup', 'created_at': '2026-03-01T00:00:05Z'},
        ]
        self.backend.state['events_trimmed'] = 100
        self.backend.state['event_comment_ids'] = {}
        self.backend.state['events'] = [
            {'time': '2026-03-01T00:00:05Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'legacy-dup'},
        ]
        self.assertEqual(404, self._entry(self.admin, '%s-clegacy_c1' % self.task).status)
        r2 = self._entry(self.admin, '%s-clegacy_c2' % self.task)
        self.assertEqual(200, r2.status, r2.data)
        self.assertEqual('%s-clegacy_c2' % self.task, r2.data['entry_id'])
        self.assertEqual('legacy-dup', r2.data['entry']['body'])

    def test_r4_inmemory_enriched_cjk_user_name_wire_bytes_under_1mib(self):
        # Unknown 96-CJK-char native actor is echoed into user_name (288 UTF-8 bytes per item):
        # HTTP wire bytes MUST stay <= 1 MiB even at limit=100.
        self.backend.state['events'][:] = [
            {'project': self.project, 'task': self.task, 'actor': '界' * 96, 'action': 'comment',
             'time': '2026-01-01T00:00:00Z', 'entry_id': 'cjk-%03d' % i, 'detail': 'x' * 5080}
            for i in range(100)
        ]
        page = self._history(self.admin, {'whole': 'true', 'limit': 100})
        self.assertEqual(200, page.status, page.data)
        self.assertLessEqual(len(page.body), 1024 * 1024,
                             'InMemory enriched HTTP wire bytes %d > 1 MiB' % len(page.body))
        self.assertGreater(len(page.data['items']), 0)

    # -- r5 fail-first pins (InMemoryBackend, rc-529r4.json) -----------------
    def test_r5_inmemory_explicit_whole_false_applies_logical_visibility(self):
        import http_auth
        principal = self.service.authenticate(self.admin)
        task_obj = self.backend.state['tasks'][self.task]
        # Clear task creation event so counts are exact.
        self.backend.state['events'][:] = []
        # 1. Ordinary comment.
        posted = self.request('POST', '/v1/projects/%s/tasks/%s/comments' % (self.project, self.task),
                              {'text': 'visible-ordinary'}, token=self.admin, key='m529-r5-wf-1')
        self.assertEqual(201, posted.status, posted.data)
        # 2. Unresolved detail-less comment event.
        self.backend.state['events'].append({
            'time': '2026-03-01T00:00:05Z', 'project': self.project, 'task': self.task,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
        })
        # 3. Mapped detail-less reserved comment.
        res_rec = dict(id='comment_r5_wf_res', issue_id=self.task, author='admin',
                       text='Kind: reference-entry-v1\n{"key": "wf.mapped.secret"}',
                       created_at='2026-03-01T00:00:10Z')
        task_obj.setdefault('comments', []).append(res_rec)
        self.backend._event(self.project, self.task, 'comment', principal, 'admin', comment_id=res_rec['id'])
        # 4. Detailed reserved comment + fragmented reserved comment.
        self.backend.state['events'].extend([
            {'time': '2026-03-01T00:00:15Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'detail': 'Kind: reference-entry-v1\n{"key": "wf.detailed.secret"}'},
            {'time': '2026-03-01T00:00:20Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'entry_id': 'wf-frag-res', 'body': 'Kind: ', 'body_offset': 0,
             'continued': True, 'user_id': 'u_admin', 'actor': 'admin'},
            {'time': '2026-03-01T00:00:20Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'entry_id': 'wf-frag-res',
             'body': 'reference-entry-v1\n{"key": "wf.frag.secret"}', 'body_offset': 6,
             'continued': False, 'user_id': 'u_admin', 'actor': 'admin'},
        ])

        # Persist and reload to verify reload parity too.
        self.store.save()
        reloaded_store = http_auth.Store(self.tmp_path / 'state.json')
        reloaded_service = http_auth.Service(reloaded_store, public_url='https://office.example.invalid')
        reloaded = http_service.InProcessBackend(reloaded_service)

        # Every opt-in HTTP variant including explicit whole=false alone excludes all reserved/unresolved events.
        for params in (
            {'whole': 'false', 'limit': 50},
            {'whole': 'false', 'order': 'oldest', 'limit': 50},
            {'whole': 'false', 'order': 'newest', 'limit': 50},
            {'whole': 'false', 'since': '2020-01-01T00:00:00Z', 'limit': 50},
            {'order': 'oldest', 'limit': 50},
            {'whole': 'true', 'limit': 50},
        ):
            with self.subTest(params=params):
                resp = self._history(self.admin, params)
                self.assertEqual(200, resp.status, resp.data)
                self.assertIn('history_capabilities', resp.data)
                self.assertEqual(1, resp.data['total'], (params, resp.data))
                self.assertEqual(1, len(resp.data['items']), (params, resp.data))
                raw_text = resp.body.decode('utf-8')
                for secret in ('wf.mapped.secret', 'wf.detailed.secret', 'wf.frag.secret'):
                    self.assertNotIn(secret, raw_text)

        # Direct backend call with opt_in=True and whole=False applies logical visibility after reload.
        direct_opt = reloaded.task_history(self.project, self.task, 50, 0, whole=False, opt_in=True)
        self.assertEqual(1, direct_opt['total'])
        self.assertEqual(1, len(direct_opt['items']))

        # Plain default read (no opt-in selector) keeps the existing raw exception.
        plain = self._history(self.admin, {'limit': 50})
        self.assertEqual(200, plain.status, plain.data)
        self.assertNotIn('history_capabilities', plain.data)
        self.assertEqual(5, plain.data['total'])

    def test_r5_inmemory_disjoint_ids_no_sha_whitespace_nul_or_nonwhole_breaks(self):
        import briefing as briefing_mod
        long_id = 'e' * 513
        crafted_511 = ('e' * 442) + '~sha:' + sha256_utf8(long_id)
        crafted_512 = ('e' * 443) + '~sha:' + sha256_utf8(long_id)
        self.backend.state['events'][:] = [
            {'entry_id': long_id, 'action': 'comment', 'detail': 'BODY-FROM-513',
             'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
            {'entry_id': crafted_511, 'action': 'comment', 'detail': 'BODY-FROM-CRAFTED-511',
             'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
            {'entry_id': crafted_512, 'action': 'comment', 'detail': 'BODY-FROM-CRAFTED-512',
             'time': '2026-01-01T00:00:03Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
            {'entry_id': 'dup-id', 'action': 'comment', 'detail': 'BODY-DUP-CLEAN',
             'time': '2026-01-01T00:00:04Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
            {'entry_id': ' dup-id ', 'action': 'comment', 'detail': 'BODY-DUP-PADDED',
             'time': '2026-01-01T00:00:05Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
            {'entry_id': '\x00   leading', 'action': 'comment', 'detail': 'BODY-NUL-LEADING',
             'time': '2026-01-01T00:00:06Z', 'project': self.project, 'task': self.task, 'actor': 'admin'},
        ]
        expected_bodies = [
            'BODY-FROM-513', 'BODY-FROM-CRAFTED-511', 'BODY-FROM-CRAFTED-512',
            'BODY-DUP-CLEAN', 'BODY-DUP-PADDED', 'BODY-NUL-LEADING',
        ]
        whole = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        whole_ids = [i['entry_id'] for i in whole.data['items']]
        self.assertEqual(len(expected_bodies), len(whole_ids))
        self.assertEqual(len(expected_bodies), len(set(whole_ids)), 'emitted IDs collided: %r' % (whole_ids,))
        for eid, exp_body in zip(whole_ids, expected_bodies):
            self.assertLessEqual(len(eid), briefing_mod.HISTORY_ENTRY_ID_MAX)
            self.assertEqual(eid, eid.strip(), 'emitted ID has surrounding whitespace: %r' % (eid,))
            self.assertNotIn('\x00', eid)
            got = self._entry(self.admin, eid)
            self.assertEqual((200, exp_body), (got.status, got.data.get('entry', {}).get('body')), (eid, got.data))

        # (d) Every opt-in non-whole list emits the EXACT SAME bounded, disjoint IDs and all round-trip 200.
        for params in (
            {'order': 'oldest', 'limit': 20},
            {'whole': 'false', 'limit': 20},
            {'since': '2026-01-01T00:00:00Z', 'limit': 20},
        ):
            with self.subTest(params=params):
                non_whole = self._history(self.admin, params)
                self.assertEqual(200, non_whole.status, non_whole.data)
                nw_ids = [i['entry_id'] for i in non_whole.data['items']]
                self.assertEqual(whole_ids, nw_ids)
                for eid, exp_body in zip(nw_ids, expected_bodies):
                    got = self._entry(self.admin, eid)
                    self.assertEqual((200, exp_body), (got.status, got.data.get('entry', {}).get('body')))

        # Cross-task 404 control: none of task A's IDs address anything on task B.
        other_task = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                                  {'title': 'other-task-r5'}, token=self.admin, key='m529-r5-cross-t').data['id']
        for eid in whole_ids:
            self.assertEqual(404, self._entry(self.admin, eid, task=other_task).status)

    def test_r5_inmemory_continuation_generation_refuses_real_r3_cursor(self):
        import briefing as briefing_mod
        # Exact 2-entry fixture matching r3 commit 3c470980 (`cursor_upgrade.py`).
        self.backend.state['events'][:] = [
            {'project': self.project, 'task': self.task, 'action': 'note', 'detail': word,
             'time': '2026-01-01T00:00:00Z'}
            for word in ('one', 'two')
        ]
        # Fresh r5 cursor carries the rules generation (`rv`).
        p1 = self._history(self.admin, {'whole': 'true', 'limit': 1})
        self.assertEqual(200, p1.status, p1.data)
        self.assertTrue(p1.data['next_cursor'])
        principal = self.service.authenticate(self.admin)
        r5_state = http_service.read_cursor(
            principal, self.project + '/' + self.task, {'limit': '1', 'whole': 'true'},
            p1.data['next_cursor'], key=self.service.cursor_key(),
        )
        self.assertEqual(briefing_mod.HISTORY_SNAPSHOT_RULES_VERSION, r5_state['x'].get('rv'))

        # Build the exact r3 (3c470980) in-process continuation shape: {'m': 'mem', 'snap': ..., 'o': 1}
        # WITHOUT `'rv'`, testing BOTH unchanged snap (identical to current) AND changed snap!
        for label, old_snap in (
            ('r3_mem_same_snap', r5_state['x']['snap']),
            ('r3_mem_changed_snap', '6634ee8c04bd5af2'),  # exact snap hash from 3c470980 on pp/T
        ):
            with self.subTest(case=label):
                r3_mem_x = {'m': 'mem', 'snap': old_snap, 'o': 1}
                old_http_cur = http_service.make_cursor(
                    principal, self.project + '/' + self.task, {'limit': '1', 'whole': 'true'},
                    1, r3_mem_x, key=self.service.cursor_key(),
                )
                resp = self._history(self.admin, {'whole': 'true', 'limit': 1, 'cursor': old_http_cur})
                self.assertEqual(409, resp.status, (label, resp.data))
                self.assertIn('unavailable/expired; restart history', resp.data['error']['message'])

        # Positive control: fresh r5 cursor continues to 'two', and live mutation gives stale-query 409.
        p2 = self._history(self.admin, {'whole': 'true', 'limit': 1, 'cursor': p1.data['next_cursor']})
        self.assertEqual(200, p2.status, p2.data)
        self.assertEqual(['two'], [i['body'] for i in p2.data['items']])
        self.backend.state['events'].append({
            'project': self.project, 'task': self.task, 'action': 'note', 'detail': 'three',
            'time': '2026-01-01T00:00:01Z',
        })
        mutated = self._history(self.admin, {'whole': 'true', 'limit': 1, 'cursor': p1.data['next_cursor']})
        self.assertEqual(409, mutated.status, mutated.data)
        self.assertIn('stale', mutated.data['error']['message'].lower())

    def test_r5_inmemory_fragment_non_int_offset_and_mismatched_entry_id_dropped(self):
        # (a) Non-int body_offset (str / bool) must be validated BEFORE sorting -> 200 (never 500),
        # dropping the malformed group cleanly while keeping valid entries intact.
        self.backend.state['events'][:] = [
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:00Z', 'entry_id': 'bad-off', 'body': 'A',
             'body_offset': 'bad', 'continued': True},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:00Z', 'entry_id': 'bad-off', 'body': 'B',
             'body_offset': 1, 'continued': False},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:01Z', 'entry_id': 'bool-total', 'body': 'X',
             'body_offset': 0, 'body_total_chars': True, 'continued': False},
            # (b) Adjacent fragments with mismatched entry_ids must NOT be merged into one body.
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:02Z', 'entry_id': 'entry-A', 'body': 'A',
             'body_offset': 0, 'continued': True},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:03Z', 'entry_id': 'entry-B', 'body': 'B',
             'body_offset': 1, 'continued': False},
            # Valid control entry.
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:04Z', 'entry_id': 'good-entry', 'detail': 'still-visible'},
        ]
        import activity as activity_mod
        page = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, page.status, page.data)
        self.assertEqual([(activity_mod.history_entry_id_variant('good-entry', 5), 'still-visible')],
                         [(i['entry_id'], i['body']) for i in page.data['items']])
        for dropped in ('bad-off', 'bool-total', 'entry-A', 'entry-B'):
            self.assertEqual(404, self._entry(self.admin, dropped).status, dropped)

    def test_r5_inmemory_unicode_digit_cid_key_and_same_second_detailless_ambiguity(self):
        # (G7) Non-ASCII Unicode digit key ('²'.isdigit() is True, int('²') raises ValueError)
        # in event_comment_ids MUST NOT crash with HTTP 500.
        self.backend.state['event_comment_ids'] = {'²': 'comment_x', True: 'comment_bool'}
        self.backend.state['events'][:] = [
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:00Z', 'detail': 'ok-after-unicode-key'},
        ]
        r_g7 = self._history(self.admin, {'whole': 'true', 'limit': 10})
        self.assertEqual(200, r_g7.status, r_g7.data)
        self.assertEqual(['ok-after-unicode-key'], [i['body'] for i in r_g7.data['items']])

        # (G5) At trimmed==0, an unmapped detail-less comment event sharing a second with both
        # an ordinary comment and a reserved comment must not mis-associate or duplicate the ordinary comment.
        task_obj = self.backend.state['tasks'][self.task]
        task_obj['comments'] = [
            {'id': 'c_ord', 'issue_id': self.task, 'author': 'admin',
             'text': 'ordinary-same-sec', 'created_at': '2026-03-01T00:00:00Z'},
            {'id': 'c_res', 'issue_id': self.task, 'author': 'admin',
             'text': 'Kind: reference-entry-v1\n{"key": "sec.secret"}', 'created_at': '2026-03-01T00:00:00Z'},
        ]
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {}
        self.backend.state['events'][:] = [
            {'time': '2026-03-01T00:00:00Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin'},
            {'time': '2026-03-01T00:00:00Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'ordinary-same-sec'},
        ]
        r_g5 = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, r_g5.status, r_g5.data)
        self.assertEqual([('%s-cc_ord' % self.task, 'ordinary-same-sec')],
                         [(i['entry_id'], i['body']) for i in r_g5.data['items']])
        self.assertNotIn('sec.secret', r_g5.body.decode('utf-8'))

    # -- r6 fail-first pins (InMemoryBackend, rc-529r5.json) -----------------
    def test_r6_inmemory_n1_unique_ids_for_derived_lookalikes_and_duplicate_explicits(self):
        # N1 (529r5-n1-unique-ids): every emitted entry ID must name exactly one
        # entry in a task across all three collisions (explicit == <task>-e<seq>,
        # explicit == <task>-c<cid> including overlong -c<cid>, and repeated explicit
        # IDs), each verified through /history/entry and non-whole opt-in lists.
        import briefing as briefing_mod
        t = self.task
        events = self.backend.state['events']
        base = len(events) + int(self.backend.state.get('events_trimmed') or 0)
        cid = 'comment_n1mapped'
        long_cid = 'c' * 510
        self.backend.state['tasks'][t].setdefault('comments', []).extend([
            dict(id=cid, issue_id=t, author='admin', text='REAL-COMMENT',
                 created_at='2026-01-01T00:00:06Z'),
            dict(id=long_cid, issue_id=t, author='admin', text='REAL-LONG-COMMENT',
                 created_at='2026-01-01T00:00:09Z'),
        ])

        def ev(sec, **kw):
            row = {'time': '2026-01-01T00:00:%02dZ' % sec, 'project': self.project, 'task': t,
                   'user_id': 'u_admin', 'actor': 'admin'}
            row.update(kw)
            return row

        events.extend([
            # seq base+0: explicit ID spelled like derived -e<base+1>
            ev(1, action='comment', detail='EXPLICIT-LOOKS-LIKE-E', entry_id='%s-e%d' % (t, base + 1)),
            # seq base+1: plain note event (derived ID <task>-e<base+1>)
            ev(2, action='note', detail='DERIVED-E'),
            # seq base+2 / base+4 / base+6: repeated explicit ID 'dup'
            ev(3, action='comment', detail='DUP-FIRST', entry_id='dup'),
            # seq base+3: explicit ID spelled like derived -c<cid>
            ev(4, action='comment', detail='EXPLICIT-LOOKS-LIKE-C', entry_id='%s-c%s' % (t, cid)),
            ev(5, action='comment', detail='DUP-SECOND', entry_id='dup'),
            # seq base+5: real mapped comment <task>-c<cid>
            ev(6, action='comment', detail='REAL-COMMENT'),
            ev(7, action='comment', detail='DUP-THIRD', entry_id='dup'),
            # seq base+7: explicit ID spelled like overlong derived -c<long_cid>
            ev(8, action='comment', detail='EXPLICIT-LOOKS-LIKE-LONG-C', entry_id='%s-c%s' % (t, long_cid)),
            # seq base+8: real mapped comment with overlong <long_cid>
            ev(9, action='comment', detail='REAL-LONG-COMMENT'),
        ])
        cid_map = self.backend.state.setdefault('event_comment_ids', {})
        cid_map[str(base + 5)] = cid
        cid_map[str(base + 8)] = long_cid

        whole = self._history(self.admin, {'whole': 'true', 'limit': 50})
        self.assertEqual(200, whole.status, whole.data)
        items = whole.data['items']
        ids = [i['entry_id'] for i in items]
        self.assertEqual(len(ids), len(set(ids)), 'duplicate emitted IDs within one task: %r' % (ids,))

        # Every emitted entry ID is bounded, NUL-free, strip-stable, and addresses its EXACT own entry.
        by_body = {i['body']: i['entry_id'] for i in items}
        for exp_body in (
            'EXPLICIT-LOOKS-LIKE-E', 'DERIVED-E', 'DUP-FIRST', 'DUP-SECOND', 'DUP-THIRD',
            'EXPLICIT-LOOKS-LIKE-C', 'REAL-COMMENT', 'EXPLICIT-LOOKS-LIKE-LONG-C', 'REAL-LONG-COMMENT',
        ):
            self.assertIn(exp_body, by_body, by_body)
        # Real derived entries keep their canonical derived IDs. No entry keeps the base of a repeated
        # stored ID (so a trim that evicts one holder never hands that base to another entry).
        self.assertEqual('%s-e%d' % (t, base + 1), by_body['DERIVED-E'])
        self.assertEqual('%s-c%s' % (t, cid), by_body['REAL-COMMENT'])
        self.assertNotIn('dup', ids)
        self.assertEqual(404, self._entry(self.admin, 'dup').status)
        # The displaced ID is the hashed range with a deterministic disambiguator, the raw ID plus
        # the event's own seq: '<prefix>~sha:<sha256 of the exact raw ID>~e<seq>'.
        self.assertEqual('%s-e%d~sha:%s~e%d' % (t, base + 1, sha256_utf8('%s-e%d' % (t, base + 1)), base),
                         by_body['EXPLICIT-LOOKS-LIKE-E'])
        self.assertEqual('%s-c%s~sha:%s~e%d' % (t, cid, sha256_utf8('%s-c%s' % (t, cid)), base + 3),
                         by_body['EXPLICIT-LOOKS-LIKE-C'])
        self.assertEqual('dup~sha:%s~e%d' % (sha256_utf8('dup'), base + 2), by_body['DUP-FIRST'])
        self.assertEqual('dup~sha:%s~e%d' % (sha256_utf8('dup'), base + 4), by_body['DUP-SECOND'])
        self.assertEqual('dup~sha:%s~e%d' % (sha256_utf8('dup'), base + 6), by_body['DUP-THIRD'])
        lookalike_long = '%s-c%s' % (t, long_cid)
        long_note = '~e%d' % (base + 7)
        self.assertEqual('%s~sha:%s%s' % (lookalike_long[:512 - len('~sha:') - 64 - len(long_note)],
                                          sha256_utf8(lookalike_long), long_note),
                         by_body['EXPLICIT-LOOKS-LIKE-LONG-C'])

        for item in items:
            eid = item['entry_id']
            self.assertLessEqual(len(eid), briefing_mod.HISTORY_ENTRY_ID_MAX)
            self.assertEqual(eid, eid.strip())
            self.assertNotIn('\x00', eid)
            got = self._entry(self.admin, eid)
            self.assertEqual((200, item['body']), (got.status, (got.data or {}).get('entry', {}).get('body')),
                             'entry_id %r returned wrong entry: %r' % (eid, got.data))

        # Non-whole opt-in reads emit the exact same unique IDs (and newest-first reverses them).
        for params, expected_ids in (
            ({'order': 'oldest', 'limit': 50}, ids),
            ({'order': 'newest', 'limit': 50}, list(reversed(ids))),
            ({'since': '2020-01-01T00:00:00Z', 'limit': 50}, ids),
            ({'whole': 'false', 'limit': 50}, ids),
        ):
            with self.subTest(params=params):
                resp = self._history(self.admin, params)
                self.assertEqual(200, resp.status, resp.data)
                self.assertEqual(expected_ids, [i['entry_id'] for i in resp.data['items']])

        # A paged walk emits exactly the same IDs, page by page.
        walked, cur = [], None
        while True:
            resp = self._history(self.admin, {'whole': 'true', 'limit': 2, **({'cursor': cur} if cur else {})})
            self.assertEqual(200, resp.status, resp.data)
            walked.extend(i['entry_id'] for i in resp.data['items'])
            cur = resp.data.get('next_cursor')
            if not cur:
                break
        self.assertEqual(ids, walked)

        # The IDs are a function of the stored state: a Store reload emits exactly the same ones.
        import http_auth
        self.store.save()
        reloaded = http_service.InProcessBackend(http_auth.Service(
            http_auth.Store(self.tmp_path / 'state.json'), public_url='https://office.example.invalid'))
        reloaded_ids = [i['entry_id'] for i in reloaded.task_history(self.project, self.task, 50, 0, whole=True)['items']]
        self.assertEqual(ids, reloaded_ids)

    def test_r6_inmemory_n1_hostile_explicit_ids_each_name_one_entry(self):
        # N1: a fixed hostile corpus (repeats, look-alikes of derived, hashed and variant forms,
        # padded and NUL twins, overlong twins). Whatever the spelling, the emitted IDs are unique
        # and each one returns through /history/entry the entry it is listed with.
        t = self.task
        corpus = [
            'dup', 'dup', 'dup',
            '%s-e5' % t, '%s-cX' % t, ' %s-cY ' % t, '%s-e' % t,
            'dup#1~sha:' + sha256_utf8('dup'), 'x#1~sha:' + sha256_utf8('x'),
            'padded~sha:' + sha256_utf8('padded'), 'padded', ' padded ', ' pad ', ' pad ',
            'e' * 513, ('e' * 513) + ' ',
            '\x00nul', 'nul\x00', 'nul',
            'ok-1', 'ok-2', '%s-' % t,
        ]
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:%02dZ' % (idx % 60), 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'entry_id': raw_eid, 'detail': 'BODY-%02d' % idx}
            for idx, raw_eid in enumerate(corpus)
        ]
        whole = self._history(self.admin, {'whole': 'true', 'limit': 50})
        self.assertEqual(200, whole.status, whole.data)
        items = whole.data['items']
        ids = [i['entry_id'] for i in items]
        self.assertEqual(len(corpus), len(items))
        self.assertEqual(len(ids), len(set(ids)), ids)
        for item in items:
            eid = item['entry_id']
            self.assertLessEqual(len(eid), 512)
            self.assertEqual(eid, eid.strip())
            self.assertNotIn('\x00', eid)
            got = self._entry(self.admin, eid)
            self.assertEqual((200, item['body']), (got.status, got.data['entry']['body']), (eid[:50], got.data))
        # A repeated stored ID and a derived look-alike are emitted by no entry in that spelling.
        for raw_eid in ('dup', '%s-e5' % t, '%s-cX' % t, '%s-cY' % t, '%s-e' % t):
            self.assertNotIn(raw_eid, ids, raw_eid)
            self.assertEqual(404, self._entry(self.admin, raw_eid).status, raw_eid)
        # Explicit IDs take Form X (<prefix>~sha:<sha256>~e<seq>) so no ID can change owner across trim.
        import activity as activity_mod
        by_body = {i['body']: i['entry_id'] for i in items}
        for raw_eid in ('padded', 'nul', 'ok-1', 'ok-2', '%s-' % t):
            self.assertEqual(activity_mod.history_entry_id_variant(raw_eid, corpus.index(raw_eid)),
                             by_body['BODY-%02d' % corpus.index(raw_eid)])
        for idx in (0, 1, 2):
            self.assertEqual('dup~sha:%s~e%d' % (sha256_utf8('dup'), idx), by_body['BODY-%02d' % idx])
        # A repeated PADDED ID: each holder's variant is hashed over its exact raw value, padding included.
        pad_indices = [idx for idx, raw in enumerate(corpus) if raw == ' pad ']
        self.assertEqual(2, len(pad_indices))
        for idx in pad_indices:
            self.assertEqual('pad~sha:%s~e%d' % (sha256_utf8(' pad '), idx), by_body['BODY-%02d' % idx])
        # The verbatim range still refuses `~sha:` (rc-529r4 D1 a), whether or not N1 would disambiguate
        # a collision: a stored digest form is hashed again, never emitted as spelled.
        crafted = 'padded~sha:' + sha256_utf8('padded')
        self.assertNotIn(crafted, ids)
        self.assertEqual(
            'padded~' + sha256_utf8('padded') + '~sha:' + sha256_utf8(crafted) + '~e%d' % corpus.index(crafted),
            by_body['BODY-%02d' % corpus.index(crafted)],
        )

    def test_r6_inmemory_n1_repeated_explicit_id_after_trim_same_entry_or_404_never_different(self):
        # N1 with GO-529 ruling 4: no entry keeps the base of a repeated stored ID, so after a
        # 5000-event trim evicts one holder, every previously read ID returns the SAME entry or a
        # 404, never a different entry.
        t = self.task
        events = self.backend.state['events']
        base = int(self.backend.state.get('events_trimmed') or 0) + len(events)

        def note(idx, entry_id, detail):
            return {'time': '2026-01-01T00:00:%02dZ' % (idx % 60), 'project': self.project, 'task': t,
                    'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
                    'entry_id': entry_id, 'detail': detail}

        events.extend([note(0, 'dup', 'EARLY-DUP')])
        events.extend(note(1 + n, None, 'FILLER-%02d' % n) for n in range(40))
        late_seq = base + 41
        events.extend([note(2, 'dup', 'LATE-DUP'), note(3, 'late-unique', 'LATE-UNIQUE')])
        before = self._history(self.admin, {'whole': 'true', 'limit': 100})
        self.assertEqual(200, before.status, before.data)
        read_before = [(i['entry_id'], i['body']) for i in before.data['items']]
        self.assertEqual(44, len(read_before))
        self.assertEqual(44, len({eid for eid, _b in read_before}))
        self.assertNotIn('dup', [eid for eid, _b in read_before])
        late_variant = 'dup~sha:%s~e%d' % (sha256_utf8('dup'), late_seq)
        self.assertEqual((late_variant, 'LATE-DUP'), next(p for p in read_before if p[1] == 'LATE-DUP'))

        # A trim driven from another task evicts the oldest 31 events: the task-created event,
        # EARLY-DUP and FILLER-00..28. LATE-DUP (the last holder of 'dup') survives.
        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'trim-filler'}, token=self.admin, key='m529-r6-trim-f').data['id']
        principal = self.service.authenticate(self.admin)
        for _ in range(5000 - len(events) + 30):
            self.backend._event(self.project, other, 'task-updated', principal)
        self.assertEqual(5000, len(self.backend.state['events']))
        surviving = [ev for ev in self.backend.state['events'] if ev.get('task') == t]
        self.assertNotIn('EARLY-DUP', [ev['detail'] for ev in surviving])
        self.assertIn('LATE-DUP', [ev['detail'] for ev in surviving])

        after = self._history(self.admin, {'whole': 'true', 'limit': 100})
        self.assertEqual(200, after.status, after.data)
        read_after = [(i['entry_id'], i['body']) for i in after.data['items']]
        self.assertEqual(len(surviving), len(read_after))
        self.assertEqual(len(read_after), len({eid for eid, _b in read_after}))
        for eid, body in read_before:
            got = self._entry(self.admin, eid)
            self.assertIn(got.status, (200, 404), (eid[:50], got.data))
            if got.status == 200:
                self.assertEqual(body, got.data['entry']['body'],
                                 'a previously read ID (%r) now names a different entry' % eid[:50])
        # The surviving holder keeps its Form X ID across the trim, and bare 'dup' stays 404 (c1).
        import activity as activity_mod
        self.assertEqual((late_variant, 'LATE-DUP'), next(p for p in read_after if p[1] == 'LATE-DUP'))
        self.assertEqual(404, self._entry(self.admin, 'dup').status)
        self.assertEqual((activity_mod.history_entry_id_variant('late-unique', late_seq + 1), 'LATE-UNIQUE'),
                         next(p for p in read_after if p[1] == 'LATE-UNIQUE'))

    def test_r6_inmemory_n2_same_second_detailless_comments_pair_in_order(self):
        # N2 (529r5-n2-same-second-comments): same-actor, same-second, detail-less comment events
        # (main-era task-file records) must not vanish from opt-in reads. r4's in-order pairing
        # is kept at trimmed == 0 and only a candidate that is itself reserved is suppressed. A
        # detailed event owns the comment its exact (author, time, text) matches, so a detail-less
        # event pairs in order with what is left (that keeps the r4 GLM same-second case right).
        t = self.task
        at = '2026-01-01T00:00:10Z'
        f1_text = 'Kind: task-file-v1\n{"name":"a.txt"}'
        f2_text = 'Kind: task-file-v1\n{"name":"b.txt"}'
        res_text = 'Kind: reference-entry-v1\n{"key":"n2.secret"}'

        def detailless(ts):
            return {'time': ts}

        def detailed(ts, text):
            return {'time': ts, 'detail': text}

        # The task-created event stays, so totals are the Opus MemG5Probe table's (default 3 / 2).
        base_events = [dict(ev) for ev in self.backend.state['events']]
        self.assertEqual(['task-created'], [ev.get('action') for ev in base_events])
        first_seq = int(self.backend.state.get('events_trimmed') or 0) + len(base_events)

        def seed(comments, events):
            self.backend.state['events_trimmed'] = 0
            self.backend.state['event_comment_ids'] = {}
            self.backend.state['tasks'][t]['comments'] = [
                dict(id=cid, issue_id=t, author='admin', text=text, created_at=ts)
                for cid, text, ts in comments
            ]
            self.backend.state['events'][:] = base_events + [
                dict(ev, project=self.project, task=t, action='comment', user_id='u_admin', actor='admin')
                for ev in events
            ]

        def read():
            out = {}
            for name, qs in (('default', {}), ('whole', {'whole': 'true'}),
                             ('whole_false', {'whole': 'false'}), ('order', {'order': 'newest'})):
                r = self._history(self.admin, dict(qs, limit=50))
                self.assertEqual(200, r.status, (name, r.data))
                c_items = [i for i in r.data['items'] if i.get('action', i.get('kind')) == 'comment']
                out[name] = (r.data['total'],
                             [i['body'] for i in c_items] if name == 'whole' else len(c_items),
                             r.body.decode('utf-8'))
            return out

        f1 = ('%s-ccomment_f1' % t, 200, f1_text)
        f2 = ('%s-ccomment_f2' % t, 200, f2_text)
        res404 = ('%s-ccomment_res' % t, 404, None)
        no_derived = [('%s-e%d' % (t, first_seq + n), 404, None) for n in range(2)]
        cases = [
            # label, comments, events, expected opt-in (total, whole bodies), /history/entry lookups
            ('two task-file records, same second',
             [('comment_f1', f1_text, at), ('comment_f2', f2_text, at)], [detailless(at), detailless(at)],
             (3, [f1_text, f2_text]), [f1, f2]),
            ('reserved then task-file record, same second',
             [('comment_res', res_text, at), ('comment_f1', f1_text, at)], [detailless(at), detailless(at)],
             (2, [f1_text]), [f1, res404]),
            ('task-file record then reserved, same second',
             [('comment_f1', f1_text, at), ('comment_res', res_text, at)], [detailless(at), detailless(at)],
             (2, [f1_text]), [f1, res404]),
            ('control: two task-file records, different seconds',
             [('comment_f1', f1_text, '2026-01-01T00:00:10Z'), ('comment_f2', f2_text, '2026-01-01T00:00:11Z')],
             [detailless('2026-01-01T00:00:10Z'), detailless('2026-01-01T00:00:11Z')],
             (3, [f1_text, f2_text]), [f1, f2]),
            ('reserved then task-file record, same second, ONE event: it pairs with the first candidate',
             [('comment_res', res_text, at), ('comment_f1', f1_text, at)], [detailless(at)],
             (1, []), [res404, ('%s-ccomment_f1' % t, 404, None)]),
            ('task-file record then reserved, same second, ONE event: it pairs with the first candidate',
             [('comment_f1', f1_text, at), ('comment_res', res_text, at)], [detailless(at)],
             (2, [f1_text]), [f1, res404]),
            ('GLM same-second case: detail-less event, then the detailed event of an ordinary comment',
             [('c_ord', 'ordinary-same-sec', at), ('c_res', res_text, at)],
             [detailless(at), detailed(at, 'ordinary-same-sec')],
             (2, ['ordinary-same-sec']),
             [('%s-cc_ord' % t, 200, 'ordinary-same-sec'), ('%s-cc_res' % t, 404, None)] + no_derived),
            ('GLM same-second case with ONE candidate: no duplicate of the ordinary comment',
             [('c_ord', 'ordinary-same-sec', at)], [detailless(at), detailed(at, 'ordinary-same-sec')],
             (2, ['ordinary-same-sec']), [('%s-cc_ord' % t, 200, 'ordinary-same-sec')] + no_derived),
            ('detailed reserved event, then a detail-less task-file record, same second',
             [('c_res', res_text, at), ('c_f1', f1_text, at)], [detailed(at, res_text), detailless(at)],
             (2, [f1_text]), [('%s-cc_f1' % t, 200, f1_text), ('%s-cc_res' % t, 404, None)] + no_derived),
        ]
        for label, comments, events, expected, lookups in cases:
            with self.subTest(case=label):
                seed(comments, events)
                got = read()
                total, bodies = expected
                self.assertEqual((total, bodies), got['whole'][:2], got)
                self.assertEqual((total, len(bodies)), got['whole_false'][:2], got)
                self.assertEqual((total, len(bodies)), got['order'][:2], got)
                for mode in ('whole', 'whole_false', 'order'):
                    self.assertNotIn('n2.secret', got[mode][2], mode)
                for eid, status, body in lookups:
                    r = self._entry(self.admin, eid)
                    self.assertEqual(status, r.status, (eid, r.data))
                    if status == 200:
                        self.assertEqual(body, r.data['entry']['body'], eid)

        # The pairing is a function of the stored state: a Store reload reads the two same-second
        # task-file records the same way.
        import http_auth
        seed([('comment_f1', f1_text, at), ('comment_f2', f2_text, at)], [detailless(at), detailless(at)])
        self.store.save()
        reloaded = http_service.InProcessBackend(http_auth.Service(
            http_auth.Store(self.tmp_path / 'state.json'), public_url='https://office.example.invalid'))
        self.assertEqual([f1_text, f2_text],
                         [i['body'] for i in reloaded.task_history(self.project, self.task, 50, 0, whole=True)['items']
                          if i['kind'] == 'comment'][:2])
        self.assertEqual(['%s-ccomment_f1' % t, '%s-ccomment_f2' % t],
                         [i['entry_id'] for i in reloaded.task_history(self.project, self.task, 50, 0, whole=True)['items']
                          if i['kind'] == 'comment'][:2])

    def test_r6_inmemory_n6_lone_surrogate_explicit_ids_no_500_and_addressable(self):
        # N6 (529r5-n3-n6-notes): lone-surrogate explicit entry IDs (bare, padded,
        # overlong, embedded) must never raise UnicodeEncodeError / HTTP 500 and
        # must emit valid UTF-8, bounded, distinct, HTTP-addressable entry IDs.
        import activity as activity_mod
        import briefing as briefing_mod
        raws = [
            ('\ud800', 'SURR-BARE'),
            (' \ud800', 'SURR-PADDED'),
            ('\ud800' * 600, 'SURR-OVERLONG'),
            ('abc\ud800def', 'SURR-EMBEDDED'),
            ('\ud801', 'SURR-OTHER'),
        ]
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:%02dZ' % idx, 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'entry_id': raw_eid, 'detail': body}
            for idx, (raw_eid, body) in enumerate(raws, 1)
        ]
        # Every opt-in read must answer HTTP 200 (never 500).
        whole = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        items = whole.data['items']
        self.assertEqual(len(raws), len(items))
        emitted_ids = [i['entry_id'] for i in items]
        self.assertEqual(len(raws), len(set(emitted_ids)), emitted_ids)
        for item, (_raw, exp_body) in zip(items, raws):
            eid = item['entry_id']
            self.assertLessEqual(len(eid), briefing_mod.HISTORY_ENTRY_ID_MAX)
            self.assertIn('~sha:', eid)
            self.assertEqual(eid, eid.strip())
            self.assertNotIn('\x00', eid)
            eid.encode('utf-8')  # must be valid UTF-8 (no lone surrogates)
            got = self._entry(self.admin, eid)
            self.assertEqual((200, exp_body), (got.status, (got.data or {}).get('entry', {}).get('body')))
        for qs in ({'order': 'oldest', 'limit': 20}, {'whole': 'false', 'limit': 20}):
            resp = self._history(self.admin, qs)
            self.assertEqual(200, resp.status, (qs, resp.data))
            self.assertEqual(emitted_ids, [i['entry_id'] for i in resp.data['items']])
        # Direct normalize_history_entry_id check on lone surrogates; explicit events emit Form X.
        direct_ids = [activity_mod.normalize_history_entry_id(raw_eid) for raw_eid, _b in raws]
        expected_variants = [activity_mod.history_entry_id_variant(raw_eid, idx) for idx, (raw_eid, _b) in enumerate(raws)]
        self.assertEqual(expected_variants, emitted_ids)
        for idx, (direct_eid, item, (raw_eid, _body)) in enumerate(zip(direct_ids, items, raws)):
            digest = hashlib.sha256(raw_eid.encode('utf-8', 'surrogatepass')).hexdigest()
            self.assertEqual('~sha:' + digest, direct_eid[-69:])
            self.assertTrue(item['entry_id'].endswith('~sha:%s~e%d' % (digest, idx)), item['entry_id'])
        # The canonical producer (activity.build_entries) bounds an overlong comment ID that holds a
        # lone surrogate the same way: hashed, and encodable.
        row = {'id': 'trial-task', 'title': 'T', 'comments': [
            {'id': 'c' * 600 + '\ud800', 'author': 'alex', 'text': 'canonical-surrogate-body',
             'created_at': '2026-02-01T00:00:01Z'}]}
        canonical = activity_mod.build_entries([row])[0]
        self.assertEqual('canonical-surrogate-body', canonical['body'])
        self.assertLessEqual(len(canonical['entry_id']), briefing_mod.HISTORY_ENTRY_ID_MAX)
        self.assertIn('~sha:', canonical['entry_id'])
        canonical['entry_id'].encode('utf-8')
        # A lone surrogate spelled in the lookup query is simply not an emitted ID: 404, never 500.
        spelled = self.request('GET', '/v1/projects/%s/tasks/%s/history/entry?entry_id=%%ED%%A0%%80'
                               % (self.project, self.task), token=self.admin)
        self.assertEqual(404, spelled.status, spelled.data)

    def test_r6_pin_n4_distinct_padded_spellings_hash_exact_raw_not_stripped(self):
        # Kills o_norm_hash_stripped_value (N4) by assertion FAIL:
        # two different padded spellings of the same core MUST produce distinct
        # ~sha:<sha256(raw)> digests (never sha256(raw.strip())), both emitted and
        # both addressable via /history/entry.
        import activity as activity_mod
        pairs = [
            (' dup-id ', ' dup-id'),
            ('dup-id ', '\tdup-id'),
            ('x' * 600, ('x' * 600) + ' '),
        ]
        for raw_a, raw_b in pairs:
            norm_a = activity_mod.normalize_history_entry_id(raw_a)
            norm_b = activity_mod.normalize_history_entry_id(raw_b)
            self.assertNotEqual(norm_a, norm_b, 'padded spellings collided: %r vs %r' % (raw_a[:20], raw_b[:20]))
            self.assertTrue(norm_a.endswith('~sha:' + sha256_utf8(raw_a)), norm_a)
            self.assertTrue(norm_b.endswith('~sha:' + sha256_utf8(raw_b)), norm_b)

        # Over HTTP in one task: both emitted with their exact raw digests and both looked up 200.
        padded_cases = [
            (' dup-id ', 'BODY-PAD-BOTH'),
            (' dup-id', 'BODY-PAD-LEFT'),
            ('\tdup-id', 'BODY-PAD-TAB'),
            ('dup-id ', 'BODY-PAD-RIGHT'),
        ]
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:%02dZ' % idx, 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'entry_id': raw_eid, 'detail': body}
            for idx, (raw_eid, body) in enumerate(padded_cases, 1)
        ]
        whole = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        self.assertEqual(len(padded_cases), len(whole.data['items']))
        for idx, (item, (raw_eid, exp_body)) in enumerate(zip(whole.data['items'], padded_cases)):
            eid = item['entry_id']
            self.assertTrue(eid.endswith('~sha:%s~e%d' % (sha256_utf8(raw_eid), idx)), (raw_eid, eid))
            got = self._entry(self.admin, eid)
            self.assertEqual((200, exp_body), (got.status, got.data.get('entry', {}).get('body')))

    def test_r6_pin_n7_three_fragment_mismatched_tail_and_empty_entry_id_dropped(self):
        # Kills o_frag_identity_second_only AND o_frag_identity_empty_ok (N7) by assertion FAIL:
        # (a) a 3-fragment group whose first two entry_ids match ('frag-3a', 'frag-3a') but
        #     whose third differs ('frag-3b') MUST NOT be emitted;
        # (b) multi-fragment groups with missing or empty entry_id MUST NOT be emitted.
        self.backend.state['events'][:] = [
            # 3-fragment group: A, A, B with contiguous offsets 0, 1, 2.
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:01Z', 'entry_id': 'frag-3a', 'body': 'A',
             'body_offset': 0, 'continued': True},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:01Z', 'entry_id': 'frag-3a', 'body': 'B',
             'body_offset': 1, 'continued': True},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:01Z', 'entry_id': 'frag-3b', 'body': 'C',
             'body_offset': 2, 'continued': False},
            # 2-fragment group with NO entry_id key.
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:02Z', 'body': 'X', 'body_offset': 0, 'continued': True},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:02Z', 'body': 'Y', 'body_offset': 1, 'continued': False},
            # 2-fragment group with empty string entry_id.
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:03Z', 'entry_id': '', 'body': 'P', 'body_offset': 0, 'continued': True},
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:03Z', 'entry_id': '', 'body': 'Q', 'body_offset': 1, 'continued': False},
            # Valid control entry.
            {'project': self.project, 'task': self.task, 'actor': 'admin', 'action': 'note',
             'time': '2026-01-01T00:00:04Z', 'entry_id': 'frag-ok-control', 'detail': 'still-here'},
        ]
        import activity as activity_mod
        page = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, page.status, page.data)
        self.assertEqual([(activity_mod.history_entry_id_variant('frag-ok-control', 7), 'still-here')],
                         [(i['entry_id'], i['body']) for i in page.data['items']])
        for dropped in ('frag-3a', 'frag-3b', '%s-e3' % self.task, '%s-e5' % self.task):
            self.assertEqual(404, self._entry(self.admin, dropped).status, dropped)

    def test_r6_pin_n7_inmemory_overlong_matched_comment_id_bounded_and_addressable(self):
        # Kills o_minted_c_id_unnormalized (N7) by assertion FAIL:
        # an in-process matched comment (mapped or unmapped) whose <task>-c<id> exceeds
        # 512 chars MUST be emitted bounded (<= 512) and addressable via /history/entry.
        import briefing as briefing_mod
        t = self.task
        cid_mapped = 'm' * 510
        cid_unmapped = 'u' * 510
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {'0': cid_mapped}
        self.backend.state['tasks'][t]['comments'] = [
            {'id': cid_mapped, 'issue_id': t, 'author': 'admin',
             'text': 'MAPPED-OVERLONG-BODY', 'created_at': '2026-01-01T00:00:01Z'},
            {'id': cid_unmapped, 'issue_id': t, 'author': 'admin',
             'text': 'UNMAPPED-OVERLONG-BODY', 'created_at': '2026-01-01T00:00:02Z'},
        ]
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'MAPPED-OVERLONG-BODY'},
            {'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'UNMAPPED-OVERLONG-BODY'},
        ]
        whole = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        self.assertEqual(2, len(whole.data['items']))
        emitted = [(i['entry_id'], i['body']) for i in whole.data['items']]
        self.assertNotEqual(emitted[0][0], emitted[1][0])
        for (eid, body), exp_body in zip(emitted, ('MAPPED-OVERLONG-BODY', 'UNMAPPED-OVERLONG-BODY')):
            self.assertEqual(exp_body, body)
            self.assertLessEqual(len(eid), briefing_mod.HISTORY_ENTRY_ID_MAX)
            self.assertIn('~sha:', eid)
            got = self._entry(self.admin, eid)
            self.assertEqual((200, exp_body), (got.status, got.data.get('entry', {}).get('body')))
        for qs in ({'order': 'oldest', 'limit': 20}, {'whole': 'false', 'limit': 20}):
            resp = self._history(self.admin, qs)
            self.assertEqual(200, resp.status, (qs, resp.data))
            self.assertEqual([e[0] for e in emitted], [i['entry_id'] for i in resp.data['items']])

    # -- r7 fail-first pins & F2 mutant pins (InMemoryBackend) ---------------
    def test_r7_inmemory_c1_explicit_id_lifetime_and_trim_ownership(self):
        # c1 + GO conditions 1 & 3:
        # - Every stored explicit entry_id emits Form X: <prefix>~sha:<64 hex>~e<seq> (no '#',
        #   RFC 3986 unreserved '~e<seq>'), bound to persisted global seq0 = events_trimmed + idx0.
        # - Lifetime across read -> trim -> Store reload -> second trim: evicted holder returns 404,
        #   surviving holder keeps the EXACT byte-identical ID every time, bare 'ticket-note' is 404.
        # - W1: three 'dup' holders across real trim keep global ~e<seq> (kills variant_seq_is_list_index).
        # - Lookup strip removal on in-process: '<task>-c7 ' answers 404 (not 200 '7'); blank/NUL -> 400.
        import activity as activity_mod
        import http_auth

        t = self.task
        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'r7-trim-filler'}, token=self.admin, key='r7-c1-life-filler').data['id']
        principal = self.service.authenticate(self.admin)

        def drive_trim(backend_obj, extra_evict):
            ev_list = backend_obj.state['events']
            count = max(0, 5000 - len(ev_list)) + extra_evict
            for _ in range(count):
                backend_obj._event(self.project, other, 'task-updated', principal)

        # Stage 1: single holder A ('ticket-note') read alone -> Form X, bare 'ticket-note' -> 404.
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {}
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'entry_id': 'ticket-note', 'detail': 'FIRST-HOLDER'},
        ]
        p_alone = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, p_alone.status, p_alone.data)
        self.assertEqual(1, len(p_alone.data['items']))
        id_a = p_alone.data['items'][0]['entry_id']
        exp_a = 'ticket-note~sha:%s~e0' % sha256_utf8('ticket-note')
        self.assertEqual(exp_a, id_a)
        self.assertNotIn('#', id_a)
        self.assertEqual('~e0', quote('~e0'))
        self.assertEqual(404, self._entry(self.admin, 'ticket-note').status)
        got_a = self._entry(self.admin, id_a)
        self.assertEqual((200, 'FIRST-HOLDER'), (got_a.status, (got_a.data or {}).get('entry', {}).get('body')))

        # Add filler events on `other`, then second holder B ('ticket-note') at seq 21.
        for _ in range(20):
            self.backend._event(self.project, other, 'task-updated', principal)
        seq_b = int(self.backend.state.get('events_trimmed') or 0) + len(self.backend.state['events'])
        self.assertEqual(21, seq_b)
        self.backend.state['events'].append({
            'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': t,
            'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
            'entry_id': 'ticket-note', 'detail': 'SECOND-HOLDER',
        })
        p_both = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, p_both.status, p_both.data)
        exp_b = 'ticket-note~sha:%s~e%d' % (sha256_utf8('ticket-note'), seq_b)
        self.assertEqual([(exp_a, 'FIRST-HOLDER'), (exp_b, 'SECOND-HOLDER')],
                         [(i['entry_id'], i['body']) for i in p_both.data['items']])
        self.assertEqual(404, self._entry(self.admin, 'ticket-note').status)

        # Stage 2: Trim 1 (real 5000-event trim evicting seq 0..4 -> evicts A, keeps B).
        drive_trim(self.backend, 5)
        trimmed_1 = int(self.backend.state.get('events_trimmed') or 0)
        self.assertEqual(5, trimmed_1)
        self.assertEqual(404, self._entry(self.admin, id_a).status)
        self.assertEqual(404, self._entry(self.admin, 'ticket-note').status)
        got_b1 = self._entry(self.admin, exp_b)
        self.assertEqual((200, 'SECOND-HOLDER'), (got_b1.status, (got_b1.data or {}).get('entry', {}).get('body')))
        p_after1 = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual([(exp_b, 'SECOND-HOLDER')], [(i['entry_id'], i['body']) for i in p_after1.data['items']])

        # Stage 3: Store reload -> persisted events_trimmed keeps B's ID byte-identical.
        self.store.save()
        reloaded = http_service.InProcessBackend(http_auth.Service(
            http_auth.Store(self.tmp_path / 'state.json'), public_url='https://office.example.invalid'))
        self.assertEqual(trimmed_1, int(reloaded.state.get('events_trimmed') or 0))
        rel_items = [(i['entry_id'], i['body'])
                     for i in reloaded.task_history(self.project, t, 20, 0, whole=True)['items']]
        self.assertEqual([(exp_b, 'SECOND-HOLDER')], rel_items)
        self.assertFalse(reloaded.task_history_entry(self.project, t, id_a)['found'])
        self.assertFalse(reloaded.task_history_entry(self.project, t, 'ticket-note')['found'])
        rel_b = reloaded.task_history_entry(self.project, t, exp_b)
        self.assertTrue(rel_b['found'])
        self.assertEqual('SECOND-HOLDER', rel_b['entry']['body'])

        # Stage 4: Trim 2 on reloaded backend (evicts 10 more events -> events_trimmed=15, B still survives).
        drive_trim(reloaded, 10)
        self.assertEqual(15, int(reloaded.state.get('events_trimmed') or 0))
        rel_items2 = [(i['entry_id'], i['body'])
                      for i in reloaded.task_history(self.project, t, 20, 0, whole=True)['items']]
        self.assertEqual([(exp_b, 'SECOND-HOLDER')], rel_items2)
        self.assertFalse(reloaded.task_history_entry(self.project, t, id_a)['found'])
        self.assertFalse(reloaded.task_history_entry(self.project, t, 'ticket-note')['found'])
        rel_b2 = reloaded.task_history_entry(self.project, t, exp_b)
        self.assertTrue(rel_b2['found'])
        self.assertEqual('SECOND-HOLDER', rel_b2['entry']['body'])

        # (W1) Three 'dup' holders at seq 2, 5, 8; real trim evicts seq 0..2 -> surviving seq 5 & 8 keep ~e5/~e8.
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {}
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:%02dZ' % n, 'project': self.project, 'task': t,
             'action': 'comment' if n in (2, 5, 8) else 'note', 'user_id': 'u_admin', 'actor': 'admin',
             **({'entry_id': 'dup', 'detail': 'HOLDER-%d' % n} if n in (2, 5, 8) else {'detail': 'n%d' % n})}
            for n in range(10)
        ]
        w1_before = {i['body']: i['entry_id'] for i in self._history(self.admin, {'whole': 'true', 'limit': 50}).data['items']}
        dup_d = sha256_utf8('dup')
        self.assertEqual('dup~sha:%s~e2' % dup_d, w1_before['HOLDER-2'])
        self.assertEqual('dup~sha:%s~e5' % dup_d, w1_before['HOLDER-5'])
        self.assertEqual('dup~sha:%s~e8' % dup_d, w1_before['HOLDER-8'])
        drive_trim(self.backend, 3)
        self.assertEqual(3, int(self.backend.state.get('events_trimmed') or 0))
        w1_after = {i['body']: i['entry_id'] for i in self._history(self.admin, {'whole': 'true', 'limit': 50}).data['items']}
        self.assertNotIn('HOLDER-2', w1_after)
        self.assertEqual(404, self._entry(self.admin, w1_before['HOLDER-2']).status)
        self.assertEqual(w1_before['HOLDER-5'], w1_after['HOLDER-5'])
        self.assertEqual(w1_before['HOLDER-8'], w1_after['HOLDER-8'])
        self.assertEqual((200, 'HOLDER-5'), (self._entry(self.admin, w1_before['HOLDER-5']).status,
                                             self._entry(self.admin, w1_before['HOLDER-5']).data['entry']['body']))
        self.assertEqual((200, 'HOLDER-8'), (self._entry(self.admin, w1_before['HOLDER-8']).status,
                                             self._entry(self.admin, w1_before['HOLDER-8']).data['entry']['body']))

        # GO Condition 3 on in-process: lookup does NOT strip entry_id ('<task>-c7 ' -> 404, blank/NUL -> 400).
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {'0': '7', '1': '7 '}
        self.backend.state['tasks'][t]['comments'] = [
            {'id': '7', 'issue_id': t, 'author': 'admin', 'text': 'MEM-SEVEN', 'created_at': '2026-01-01T00:00:01Z'},
            {'id': '7 ', 'issue_id': t, 'author': 'admin', 'text': 'MEM-SEVEN-PAD', 'created_at': '2026-01-01T00:00:02Z'},
        ]
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'MEM-SEVEN'},
            {'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'MEM-SEVEN-PAD'},
        ]
        raw_7 = '%s-c7' % t
        raw_7_sp = '%s-c7 ' % t
        norm_7_sp = activity_mod.normalize_history_entry_id(raw_7_sp)
        self.assertEqual([raw_7, norm_7_sp],
                         [i['entry_id'] for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']])
        self.assertEqual((200, 'MEM-SEVEN'), (self._entry(self.admin, raw_7).status,
                                              self._entry(self.admin, raw_7).data['entry']['body']))
        self.assertEqual((200, 'MEM-SEVEN-PAD'), (self._entry(self.admin, norm_7_sp).status,
                                                  self._entry(self.admin, norm_7_sp).data['entry']['body']))
        self.assertEqual(404, self._entry(self.admin, raw_7_sp).status)
        self.assertEqual(400, self._entry(self.admin, '').status)
        self.assertEqual(400, self._entry(self.admin, '   ').status)
        self.assertEqual(400, self._entry(self.admin, '%s-ca\x00b' % t).status)

    def test_r7_inmemory_c1_crafted_prefix_and_lookalike_across_real_trim(self):
        # c1: Form H (<prefix>~sha:<64 hex>) and Form X (<prefix>~sha:<64 hex>~e<seq>) are disjoint
        # for EVERY crafted prefix (B1 overlong 513, B2 leading-space 444, B3 / trim_reassigns_fallback
        # mapped overlong comment + explicit look-alike, plus '~sha:sha:' / '~sh\ud800a:' sanitization).
        import activity as activity_mod
        import http_auth

        t = self.task
        other = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                             {'title': 'r7-crafted-filler'}, token=self.admin, key='r7-c1-craft-filler').data['id']
        principal = self.service.authenticate(self.admin)
        cut = 512 - len('~sha:') - 64

        def drive_trim(extra_evict):
            ev_list = self.backend.state['events']
            for _ in range(max(0, 5000 - len(ev_list)) + extra_evict):
                self.backend._event(self.project, other, 'task-updated', principal)

        # (B1 & B2) Crafted overlong (513) and padded (444) IDs ending in '#0' or '~e0' at the cut.
        for label, raw in (
            ('B1-hash', 'a' * (cut - 2) + '#0' + 'z' * 70),
            ('B1-tilde', 'a' * (cut - 3) + '~e0' + 'z' * 70),
            ('B2-hash', ' ' + 'a' * (cut - 2) + '#0'),
            ('B2-tilde', ' ' + 'a' * (cut - 3) + '~e0'),
        ):
            with self.subTest(case=label):
                self.backend.state['events_trimmed'] = 0
                self.backend.state['event_comment_ids'] = {}
                self.backend.state['events'][:] = [
                    {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': t,
                     'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
                     'entry_id': raw, 'detail': 'HOLDER-A'},
                    {'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': t,
                     'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
                     'entry_id': raw, 'detail': 'HOLDER-B'},
                ]
                form_h = activity_mod.normalize_history_entry_id(raw)
                before = {i['body']: i['entry_id']
                          for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']}
                id_a, id_b = before['HOLDER-A'], before['HOLDER-B']
                self.assertNotEqual(form_h, id_a)
                self.assertNotEqual(form_h, id_b)
                self.assertNotEqual(id_a, id_b)
                self.assertTrue(id_a.endswith('~sha:%s~e0' % sha256_utf8(raw)), id_a)
                self.assertTrue(id_b.endswith('~sha:%s~e1' % sha256_utf8(raw)), id_b)
                self.assertEqual(1, id_a.count('~sha:'))
                self.assertEqual(1, id_b.count('~sha:'))
                self.assertLessEqual(len(id_a), 512)
                self.assertLessEqual(len(id_b), 512)
                self.assertEqual(404, self._entry(self.admin, form_h).status)

                # Real trim evicts seq 0 (HOLDER-A); HOLDER-B keeps its exact Form X ID.
                drive_trim(1)
                self.assertEqual(404, self._entry(self.admin, id_a).status)
                self.assertEqual(404, self._entry(self.admin, form_h).status)
                got_b = self._entry(self.admin, id_b)
                self.assertEqual((200, 'HOLDER-B'), (got_b.status, (got_b.data or {}).get('entry', {}).get('body')))
                # Store reload preserves exact IDs.
                self.store.save()
                reloaded = http_service.InProcessBackend(http_auth.Service(
                    http_auth.Store(self.tmp_path / 'state.json'), public_url='https://office.example.invalid'))
                self.assertFalse(reloaded.task_history_entry(self.project, t, id_a)['found'])
                rb_got = reloaded.task_history_entry(self.project, t, id_b)
                self.assertTrue(rb_got['found'])
                self.assertEqual('HOLDER-B', rb_got['entry']['body'])

        # (B3 / test_trim_reassigns_fallback) Mapped overlong comment (Form H) + explicit look-alike (Form X).
        head = t + '-c'
        for mark in ('#1', '~e1'):
            with self.subTest(case='B3-' + mark):
                cid = 'm' * (cut - len(head) - len(mark)) + mark + 'k' * 70
                raw_lookalike = head + cid
                self.backend.state['events_trimmed'] = 0
                self.backend.state['event_comment_ids'] = {'0': cid}
                self.backend.state['tasks'][t]['comments'] = [
                    {'id': cid, 'issue_id': t, 'author': 'admin', 'text': 'REAL-OVERLONG',
                     'created_at': '2026-01-01T00:00:01Z'},
                ]
                self.backend.state['events'][:] = [
                    {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': t,
                     'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'REAL-OVERLONG'},
                    {'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': t,
                     'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
                     'entry_id': raw_lookalike, 'detail': 'EXPLICIT-LOOKALIKE'},
                ]
                before = {i['body']: i['entry_id']
                          for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']}
                real_id = before['REAL-OVERLONG']
                look_id = before['EXPLICIT-LOOKALIKE']
                self.assertNotEqual(real_id, look_id)
                self.assertTrue(real_id.endswith('~sha:' + sha256_utf8(raw_lookalike)))
                self.assertTrue(look_id.endswith('~sha:%s~e1' % sha256_utf8(raw_lookalike)))
                drive_trim(1)
                self.assertEqual(404, self._entry(self.admin, real_id).status)
                got_look = self._entry(self.admin, look_id)
                self.assertEqual((200, 'EXPLICIT-LOOKALIKE'),
                                 (got_look.status, (got_look.data or {}).get('entry', {}).get('body')))

        # Prefix '~sha:' sanitization: nested '~sha:sha:' and surrogate-split '~sh\ud800a:' leave '~sha:' count == 1.
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {'0': '~sha:sha:', '1': '~sh\ud800a:'}
        self.backend.state['tasks'][t]['comments'] = [
            {'id': '~sha:sha:', 'issue_id': t, 'author': 'admin', 'text': 'CM-NESTED', 'created_at': '2026-01-01T00:00:01Z'},
            {'id': '~sh\ud800a:', 'issue_id': t, 'author': 'admin', 'text': 'CM-SURR-SPLIT', 'created_at': '2026-01-01T00:00:02Z'},
        ]
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'CM-NESTED'},
            {'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'detail': 'CM-SURR-SPLIT'},
            {'time': '2026-01-01T00:00:03Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'entry_id': '~sha:sha:', 'detail': 'EX-NESTED'},
            {'time': '2026-01-01T00:00:04Z', 'project': self.project, 'task': t,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin', 'entry_id': '~sh\ud800a:', 'detail': 'EX-SURR-SPLIT'},
        ]
        san_page = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, san_page.status, san_page.data)
        self.assertEqual(4, len(san_page.data['items']))
        for item in san_page.data['items']:
            eid = item['entry_id']
            self.assertEqual(1, eid.count('~sha:'), eid)
            self.assertFalse(any('\ud800' <= ch <= '\udfff' for ch in eid), eid)
            got = self._entry(self.admin, eid)
            self.assertEqual((200, item['body']), (got.status, (got.data or {}).get('entry', {}).get('body')))

    def test_r7_pin_f2_n2_exact_claims_three_same_second_comments(self):
        # F2(c) mutant pin: kills all 8 N2 exact-claim bookkeeping mutants (W3 and W7) by assertion FAIL:
        # f_n2_source_index_not_deleted, f_n2_claims_take_mapped_comments, f_n2_claims_reuse_one_comment,
        # f_n2_claims_no_break, f_n2_mapped_events_claim_too, f_n2_explicit_id_events_claim_too,
        # f_n2_claim_ignores_time, f_n2_claim_ignores_author.
        t = self.task
        at = '2026-01-01T00:00:10Z'
        later = '2026-01-01T00:00:20Z'
        res = 'Kind: reference-entry-v1\n{"key":"r7.w7.secret"}'

        def ev(sec, **kw):
            row = {'time': '2026-01-01T00:00:%02dZ' % sec, 'project': self.project, 'task': t,
                   'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin'}
            row.update(kw)
            return row

        def run_case(comments, events, cid_map=None):
            self.backend.state['events_trimmed'] = 0
            self.backend.state['event_comment_ids'] = dict(cid_map or {})
            self.backend.state['tasks'][t]['comments'] = list(comments)
            self.backend.state['events'][:] = list(events)
            resp = self._history(self.admin, {'whole': 'true', 'limit': 20})
            self.assertEqual(200, resp.status, resp.data)
            return sorted((i['entry_id'], i['body']) for i in resp.data['items'])

        # W3 (kills f_n2_source_index_not_deleted): [RECORD-1, 'x', RECORD-2] + [detailless, detailless, detailed 'x'].
        w3_rows = run_case(
            [{'id': 'f1', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-1', 'created_at': at},
             {'id': 'cx', 'issue_id': t, 'author': 'admin', 'text': 'x', 'created_at': at},
             {'id': 'f2', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-2', 'created_at': at}],
            [ev(10), ev(10), ev(10, detail='x')],
        )
        self.assertEqual(sorted([('%s-cf1' % t, 'RECORD-1'), ('%s-ccx' % t, 'x'), ('%s-cf2' % t, 'RECORD-2')]), w3_rows)

        # W7: time (kills f_n2_claim_ignores_time)
        with self.subTest(case='time'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': later}],
                [ev(10), ev(20, detail='same')],
            )
            self.assertEqual(sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same')]), rows)

        # W7: author (kills f_n2_claim_ignores_author)
        with self.subTest(case='author'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'c2', 'issue_id': t, 'author': 'bob', 'text': 'same', 'created_at': at}],
                [ev(10), ev(10, detail='same', actor='bob')],
            )
            self.assertEqual(sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same')]), rows)

        # W7: mapped (kills f_n2_mapped_events_claim_too)
        with self.subTest(case='mapped'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at}],
                [ev(10, detail='same'), ev(10)],
                cid_map={'0': 'c1'},
            )
            self.assertEqual(sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same')]), rows)

        # W7: explicit (kills f_n2_explicit_id_events_claim_too)
        with self.subTest(case='explicit'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at}],
                [ev(10, detail='same', entry_id='x-1'), ev(10)],
            )
            self.assertEqual(2, len(rows), rows)
            self.assertIn(('%s-cc1' % t, 'same'), rows)

        # W7: two-claims & two-claims-2 (kills f_n2_claims_reuse_one_comment)
        for label, evs in (
            ('two-claims', [ev(10, detail='same'), ev(10, detail='same'), ev(10)]),
            ('two-claims-2', [ev(10, detail='same'), ev(10), ev(10, detail='same')]),
        ):
            with self.subTest(case=label):
                rows = run_case(
                    [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                     {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                     {'id': 'f3', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-3', 'created_at': at}],
                    evs,
                )
                self.assertEqual(
                    sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same'), ('%s-cf3' % t, 'RECORD-3')]),
                    rows,
                )

        # W7: one-claim (kills f_n2_claims_no_break)
        with self.subTest(case='one-claim'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at}],
                [ev(10, detail='same'), ev(10)],
            )
            self.assertEqual(sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same')]), rows)

        # W7: claimed-cid & claimed-cid-2 (kills f_n2_claims_take_mapped_comments)
        with self.subTest(case='claimed-cid'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'f3', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-3', 'created_at': at}],
                [ev(10), ev(10, detail='same'), ev(10)],
                cid_map={'0': 'c1'},
            )
            self.assertEqual(
                sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same'), ('%s-cf3' % t, 'RECORD-3')]),
                rows,
            )
        with self.subTest(case='claimed-cid-2'):
            rows = run_case(
                [{'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
                 {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at}],
                [ev(10, detail='same'), ev(10), ev(10, detail='same')],
                cid_map={'0': 'c1'},
            )
            self.assertEqual(sorted([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same')]), rows)

        # W7: reserved-pair
        with self.subTest(case='reserved-pair'):
            rows = run_case(
                [{'id': 'r1', 'issue_id': t, 'author': 'admin', 'text': res, 'created_at': at},
                 {'id': 'f2', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-2', 'created_at': at}],
                [ev(10), ev(10)],
            )
            self.assertEqual([('%s-cf2' % t, 'RECORD-2')], rows)
            self.assertNotIn('r7.w7.secret', json.dumps(rows))

    def test_r7_pin_f2_n2_post_trim_guard_same_second_records(self):
        # F2(d) mutant pin (W8): kills f_n2_post_trim_guard_removed by assertion FAIL.
        # After a trim evicts one of two same-second events, the surviving unmapped event must NOT
        # be mis-paired with the evicted twin's comment ID.
        t = self.task
        at = '2026-01-01T00:00:10Z'

        def ev(**kw):
            row = {'time': at, 'project': self.project, 'task': t,
                   'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin'}
            row.update(kw)
            return row

        # Case 1: two same-second detail-less records.
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {}
        self.backend.state['tasks'][t]['comments'] = [
            {'id': 'f1', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-1', 'created_at': at},
            {'id': 'f2', 'issue_id': t, 'author': 'admin', 'text': 'RECORD-2', 'created_at': at},
        ]
        self.backend.state['events'][:] = [ev(), ev()]
        before_dl = [(i['entry_id'], i['body'])
                     for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']]
        self.assertEqual([('%s-cf1' % t, 'RECORD-1'), ('%s-cf2' % t, 'RECORD-2')], before_dl)
        # Evict event 0 via trim.
        del self.backend.state['events'][:1]
        self.backend.state['events_trimmed'] = 1
        after_dl = [(i['entry_id'], i['body'])
                    for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']]
        self.assertEqual([], after_dl)
        self.assertEqual(404, self._entry(self.admin, '%s-cf1' % t).status)
        self.assertEqual(404, self._entry(self.admin, '%s-cf2' % t).status)

        # Case 2: two same-second, same-text detailed comments.
        self.backend.state['events_trimmed'] = 0
        self.backend.state['event_comment_ids'] = {}
        self.backend.state['tasks'][t]['comments'] = [
            {'id': 'c1', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
            {'id': 'c2', 'issue_id': t, 'author': 'admin', 'text': 'same', 'created_at': at},
        ]
        self.backend.state['events'][:] = [ev(detail='same'), ev(detail='same')]
        before_det = [(i['entry_id'], i['body'])
                      for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']]
        self.assertEqual([('%s-cc1' % t, 'same'), ('%s-cc2' % t, 'same')], before_det)
        del self.backend.state['events'][:1]
        self.backend.state['events_trimmed'] = 1
        after_det = [(i['entry_id'], i['body'])
                     for i in self._history(self.admin, {'whole': 'true', 'limit': 20}).data['items']]
        self.assertEqual([('%s-e1' % t, 'same')], after_det)
        self.assertEqual(404, self._entry(self.admin, '%s-cc1' % t).status)

    def test_r7_pin_f2_n6_low_surrogates_and_prefix_strip(self):
        # F2(e) mutant pin (W5 & W6): kills f_n6_only_high_surrogates, f_n6_prefix_keeps_low_surrogates,
        # and f_n6_prefix_strip_after_filter_removed by assertion FAIL (0 ERRORs).
        import activity as activity_mod

        # W5: low surrogates U+DC00..U+DFFF MUST be hashed and MUST leave no surrogate in output.
        for raw in ('\udc00', '\udfff', 'a\udc00b'):
            out = activity_mod.normalize_history_entry_id(raw)
            self.assertIn('~sha:', out, 'low surrogate %r was not hashed' % (raw,))
            self.assertFalse(any('\ud800' <= ch <= '\udfff' for ch in out),
                             'output for %r still holds lone surrogate: %r' % (raw, out))
            self.assertEqual(out, out.strip(), out)
            self.assertEqual('~sha:' + hashlib.sha256(raw.encode('utf-8', 'surrogatepass')).hexdigest(), out[-69:])

        # W6: surrogates removed from kept prefix MUST drop low surrogates AND re-strip whitespace.
        for raw, exp_prefix in (
            ('ab\udc00cd ', 'abcd'),
            ('ab \udc00', 'ab'),
            ('ab \ud800', 'ab'),
            ('\ud800 ab', 'ab'),
            (' \udc00 ab', 'ab'),
        ):
            out = activity_mod.normalize_history_entry_id(raw)
            self.assertIn('~sha:', out, raw)
            self.assertFalse(any('\ud800' <= ch <= '\udfff' for ch in out),
                             'prefix for %r still holds lone surrogate: %r' % (raw, out))
            self.assertEqual(out, out.strip(), out)
            self.assertEqual(exp_prefix, out[:-69], (raw, out))
            out.encode('utf-8')

        # HTTP opt-in round-trip for low-surrogate explicit IDs.
        self.backend.state['events_trimmed'] = 0
        self.backend.state['events'][:] = [
            {'time': '2026-01-01T00:00:01Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'entry_id': '\udc00', 'detail': 'LOW-BARE'},
            {'time': '2026-01-01T00:00:02Z', 'project': self.project, 'task': self.task,
             'action': 'comment', 'user_id': 'u_admin', 'actor': 'admin',
             'entry_id': 'ab \udc00', 'detail': 'LOW-SPACE'},
        ]
        whole = self._history(self.admin, {'whole': 'true', 'limit': 20})
        self.assertEqual(200, whole.status, whole.data)
        self.assertEqual(2, len(whole.data['items']))
        for item in whole.data['items']:
            eid = item['entry_id']
            self.assertFalse(any('\ud800' <= ch <= '\udfff' for ch in eid))
            self.assertEqual(eid, eid.strip())
            got = self._entry(self.admin, eid)
            self.assertEqual((200, item['body']), (got.status, (got.data or {}).get('entry', {}).get('body')))


class OldHttpServerDetection529Tests(unittest.TestCase):
    """Condition 4: Client detects a released 4aec2c8f server that returns 200 ignoring new keys."""

    def setUp(self):
        class Old4aecHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if '/history/entry' in self.path:
                    payload = json.dumps({'error': {'code': 'not_found', 'message': 'Not found'}}).encode('utf-8')
                    self.send_response(404)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                # Exact 4aec2c8f /history 200 payload: ignores order=, since=, whole=true.
                body = {
                    'items': [
                        {'entry_id': 't1-c1', 'kind': 'comment', 'timestamp': '2026-02-01T00:00:01Z',
                         'author': {'text': 'alex', 'omitted_chars': 0}, 'body': 'part1',
                         'body_offset': 0, 'body_total_chars': 5000, 'continued': True, 'user_name': 'alex'},
                    ],
                    'total': 3, 'next_cursor': None, 'order': 'oldest-first', 'kind': None,
                    'truncated': False, 'since_checkpoint': None, 'checkpoint_author': None,
                    'checkpoint_timestamp': None, 'checkpoint_coverage': None,
                    'unverified_entries': 0, 'checkpoint_note': None,
                }
                payload = json.dumps(body).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = socketserver.TCPServer(('127.0.0.1', 0), Old4aecHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = http_client.Client('http://127.0.0.1:%d' % self.port).use_credential('tok-test')

    def test_old_http_server_ignoring_new_selectors_refused_by_client_and_default_still_works(self):
        # Plain default read still succeeds against the old server.
        plain = self.client.history('proj1', 't1', limit=5)
        self.assertEqual('oldest-first', plain['order'])

        # Each new mode must fail explicitly rather than silently returning old 200 data.
        for kwargs in (
            {'order': 'newest', 'limit': 2},
            {'order': 'oldest', 'limit': 2},
            {'since': '2026-02-01T00:00:02Z', 'limit': 5},
            {'whole': True, 'limit': 5},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(http_client.HttpApiError) as caught:
                    self.client.history('proj1', 't1', **kwargs)
                self.assertEqual('unsupported_server', caught.exception.code)

        # /history/entry on old server returns 404.
        with self.assertRaises(http_client.HttpApiError) as caught:
            self.client.history_entry('proj1', 't1', 't1-c1')
        self.assertEqual(404, caught.exception.status)

    def test_r3_client_refuses_mismatched_since_instant_echo(self):
        # A server that echoes history_capabilities + since_inclusive: true but a DIFFERENT
        # since instant must be refused by Client.history.
        class BadSinceHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                body = {
                    'items': [], 'total': 0, 'next_cursor': None, 'order': 'oldest-first',
                    'kind': None, 'truncated': False, 'since_checkpoint': None,
                    'checkpoint_author': None, 'checkpoint_timestamp': None,
                    'checkpoint_coverage': None, 'unverified_entries': 0, 'checkpoint_note': None,
                    'history_capabilities': ['order', 'since', 'whole', 'entry'],
                    'since': '2026-01-01T00:00:00Z', 'since_inclusive': True,
                }
                payload = json.dumps(body).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = socketserver.TCPServer(('127.0.0.1', 0), BadSinceHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        cli = http_client.Client('http://127.0.0.1:%d' % srv.server_address[1]).use_credential('tok')
        with self.assertRaises(http_client.HttpApiError) as caught:
            cli.history('proj1', 't1', since='2026-02-01T12:00:00+02:00')
        self.assertEqual('unsupported_server', caught.exception.code)
        # Equivalent instant in a different offset (+02:00 == Z) succeeds.
        ok = cli.history('proj1', 't1', since='2026-01-01T02:00:00+02:00')
        self.assertEqual('2026-01-01T00:00:00Z', ok['since'])


@unittest.skipIf(rb.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class RealBdHistoryReads529Tests(unittest.TestCase):
    """Transport-contract smoke check against a real pinned bd when available.

    Reuses the scratch Dolt + bd fixture helpers from ``test_bd_label_aliases`` without
    subclassing ``RealBdLabelAliasTests``, so only this class's own test runs.
    """

    PASSWORD = rb.RealBdLabelAliasTests.PASSWORD
    READY_TRIES = rb.RealBdLabelAliasTests.READY_TRIES
    READY_PAUSE = rb.RealBdLabelAliasTests.READY_PAUSE
    BD_TIMEOUT = rb.RealBdLabelAliasTests.BD_TIMEOUT
    INIT_TIMEOUT = rb.RealBdLabelAliasTests.INIT_TIMEOUT
    SQL_TIMEOUT = rb.RealBdLabelAliasTests.SQL_TIMEOUT
    _free_port = rb.RealBdLabelAliasTests.__dict__['_free_port']
    _stop_server = rb.RealBdLabelAliasTests.__dict__['_stop_server']
    _signalled = rb.RealBdLabelAliasTests.__dict__['_signalled']
    _watch_signals = rb.RealBdLabelAliasTests.__dict__['_watch_signals']
    _await_server = rb.RealBdLabelAliasTests.__dict__['_await_server']
    _set_root_password = rb.RealBdLabelAliasTests.__dict__['_set_root_password']
    setUpClass = rb.RealBdLabelAliasTests.__dict__['setUpClass']
    tearDownClass = rb.RealBdLabelAliasTests.__dict__['tearDownClass']
    bd = rb.RealBdLabelAliasTests.bd

    def test_real_bd_history_order_since_whole_and_entry_lookup(self):
        import endpoint
        created_proc = self.bd('create', 'Real bd history 529', '--type', 'task', '--json')
        self.assertEqual(created_proc.returncode, 0, created_proc.stderr)
        tid = json.loads(created_proc.stdout)['id']

        long_body = 'real-bd-whole-' + ('é' * 3000)
        c1_proc = self.bd('comments', 'add', tid, 'first comment', '--json')
        self.assertEqual(c1_proc.returncode, 0, c1_proc.stderr)
        c2_proc = self.bd('comments', 'add', tid, long_body, '--json')
        self.assertEqual(c2_proc.returncode, 0, c2_proc.stderr)

        # Newest-first whole read through the real endpoint + real bd.
        reply = endpoint.execute(self.root, {
            'project': 'pp', 'actor': 'op', 'action': 'history',
            'args': [tid, '--order', 'newest', '--whole', '--limit', '10', '--json'],
        })
        self.assertEqual(0, reply['returncode'], reply)
        data = json.loads(reply['stdout'])
        self.assertEqual('newest-first', data['order'])
        self.assertTrue(data['whole'])
        self.assertGreaterEqual(len(data['entries']), 2)
        newest = data['entries'][0]
        self.assertEqual(long_body, newest['body'])
        self.assertEqual(long_body, newest['text'])
        self.assertEqual(len(long_body.encode('utf-8')), newest['body_bytes'])
        self.assertEqual(sha256_utf8(long_body), newest['body_sha256'])
        self.assertFalse(newest['continued'])

        # Inclusive --since using the newest comment's timestamp includes that entry.
        since_reply = endpoint.execute(self.root, {
            'project': 'pp', 'actor': 'op', 'action': 'history',
            'args': [tid, '--order', 'newest', '--since', newest['timestamp'],
                     '--whole', '--limit', '10', '--json'],
        })
        self.assertEqual(0, since_reply['returncode'], since_reply)
        since_data = json.loads(since_reply['stdout'])
        self.assertEqual(newest['timestamp'], since_data['since'])
        self.assertTrue(since_data['since_inclusive'])
        self.assertIn(newest['entry_id'], [e['entry_id'] for e in since_data['entries']])

        # Single-entry lookup by exact exposed entry_id.
        eid = newest['entry_id']
        one = endpoint.execute(self.root, {
            'project': 'pp', 'actor': 'op', 'action': 'history',
            'args': [tid, '--entry-id', eid, '--json'],
        })
        self.assertEqual(0, one['returncode'], one)
        one_data = json.loads(one['stdout'])
        self.assertTrue(one_data['found'])
        self.assertFalse(one_data['over_limit'])
        self.assertEqual(eid, one_data['entry_id'])
        self.assertEqual(long_body, one_data['entry']['body'])
        self.assertEqual(long_body, one_data['entry']['text'])
        self.assertEqual(sha256_utf8(long_body), one_data['entry']['body_sha256'])

    def test_r3_real_bd_two_projects_member_of_both_wrong_pid_404_and_multipage_cursor(self):
        import admin as admin_mod
        import http_auth
        import subprocess

        # Initialize a second real bd project `qq` on the same scratch Dolt server.
        qq_dir = self.root / 'projects' / 'qq'
        if not qq_dir.exists():
            qq_dir.mkdir(parents=True)
            init = subprocess.run(
                [str(self.bd_path), 'init', '--server', '--external', '--server-host', '127.0.0.1',
                 '--server-port', str(self.port), '--server-user', 'root', '--prefix', 'qq',
                 '--database', 'qq', '--skip-agents', '--skip-hooks', '--non-interactive'],
                cwd=str(qq_dir), env=admin_mod.environment(self.root),
                capture_output=True, text=True, timeout=self.INIT_TIMEOUT,
            )
            self.assertEqual(0, init.returncode, init.stderr or init.stdout)

        # Seed one task with 5 comments in project `pp`.
        created = self.bd('create', 'Real bd HTTP two-project task', '--type', 'task', '--json')
        self.assertEqual(0, created.returncode, created.stderr)
        tid = json.loads(created.stdout)['id']
        bodies = ['rb-msg-1', 'rb-msg-2', 'rb-msg-3', 'rb-msg-4', 'rb-long-' + ('é' * 2500)]
        for body in bodies:
            cproc = self.bd('comments', 'add', tid, body, '--json')
            self.assertEqual(0, cproc.returncode, cproc.stderr)

        # Mount real http_service + EndpointBackend -> real endpoint.py -> real bd.
        store = http_auth.Store(self.root / 'http-r3-real-bd.json')
        admin_user = http_auth.Service.bootstrap_superuser(store, 'admin', 'admin-password-1')
        service = http_auth.Service(store, public_url='https://office.example.invalid')
        admin_tok = service.login('admin', 'admin-password-1')['session_token']
        admin_p = service.authenticate(admin_tok)
        alex_id = service.create_user(admin_p, 'alex')['id']
        with store.lock:
            for pid, name in (('pp', 'PP'), ('qq', 'QQ')):
                service.state['projects'][pid] = {'id': pid, 'name': name}
                service.state['memberships'].setdefault(pid, {})[alex_id] = 'contributor'
            store.save()

        backend = http_service.EndpointBackend(
            sys.executable, str(ROOT / 'endpoint.py'), str(self.root), service=service,
        )
        server = http_service.create_server(service, backend, host='127.0.0.1', port=0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base_url = 'http://127.0.0.1:%d' % server.server_address[1]
        admin_cli = http_client.Client(base_url)
        admin_cli.login('admin', 'admin-password-1')
        admin_cli.request('POST', '/v1/accounts/%s/password' % alex_id, {'new_password': 'alex-password-1'})
        for pid in ('pp', 'qq'):
            admin_cli.request('POST', '/v1/projects/%s/confirm' % pid, {})

        cli = http_client.Client(base_url)
        cli.login('alex', 'alex-password-1')

        # Real-bd multi-page HTTP cursor round trip on `pp` with kind, order, since, and whole.
        walked, cur, pages = [], None, 0
        while pages < 10:
            pages += 1
            page = cli.history('pp', tid, limit=2, cursor=cur,
                               kind='comment', order='newest',
                               since='2020-01-01T00:00:00Z', whole=True)
            self.assertEqual('newest-first', page['order'])
            self.assertTrue(page['whole'])
            walked.extend(page['items'])
            cur = page['next_cursor']
            if cur is not None:
                self.assertLessEqual(len(cur), http_service.MAX_CURSOR)
            else:
                break
        self.assertGreaterEqual(pages, 3)
        self.assertEqual(bodies[::-1], [i['body'] for i in walked])
        self.assertEqual(sha256_utf8(bodies[-1]), walked[0]['body_sha256'])

        # Exact entry lookup succeeds under `pp`.
        eid = walked[0]['entry_id']
        ok_entry = cli.history_entry('pp', tid, eid)
        self.assertEqual(bodies[-1], ok_entry['entry']['body'])
        self.assertEqual(sha256_utf8(bodies[-1]), ok_entry['entry']['body_sha256'])

        # Member of BOTH `pp` and `qq` requesting `pp`'s task under `qq` MUST get 404 on BOTH routes.
        with self.assertRaises(http_client.HttpApiError) as caught_hist:
            cli.history('qq', tid, limit=5)
        self.assertEqual(404, caught_hist.exception.status)

        with self.assertRaises(http_client.HttpApiError) as caught_entry:
            cli.history_entry('qq', tid, eid)
        self.assertEqual(404, caught_entry.exception.status)


if __name__ == '__main__':
    unittest.main()
