"""History reads (kittrial-5bb.529): newest-first and since=, whole comments with
canonical body + one-release text alias + body_bytes + body_sha256, single-entry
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
            encoded_len = len(json.dumps(resp.data, ensure_ascii=False).encode('utf-8'))
            self.assertLessEqual(encoded_len, 1024 * 1024 + 4096)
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

        # 2. Explicit entry_id on a fixture event -> keeps explicit entry_id
        self.backend.state['events'].append({
            'time': '2026-03-01T00:05:00Z', 'project': self.project, 'task': self.task,
            'action': 'custom', 'user_id': 'u_admin', 'actor': 'admin',
            'detail': 'explicit-detail', 'entry_id': 'explicit-id-42',
        })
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
        self.assertIn('explicit-id-42', ids)
        self.assertIn('%s-e%d' % (self.task, ev_idx), ids)
        self.assertEqual(snapshot_keys, [set(e.keys()) for e in self.backend.state['events']])

        # Each of the 3 IDs is directly fetchable via /history/entry.
        for eid, expected_body in (
            ('%s-c%s' % (self.task, cid), 'hello-native-comment'),
            ('explicit-id-42', 'explicit-detail'),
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


if __name__ == '__main__':
    unittest.main()
