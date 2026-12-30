"""Overview ranks first and reuses export data within the normal per-task gates."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import briefing
import http_service as web
import test_coordinator_rules_endpoint as helpers


class GroupingTests(unittest.TestCase):
    def test_bound_order_cache_and_failure_are_still_per_task(self):
        groups = []

        def batch(project, tasks):
            groups.append((project, tasks))
            return {t: {'waiting_since': t} for t in tasks if t != 't02'}

        backend = SimpleNamespace(task_detail=Mock(side_effect=AssertionError), task_details=batch)
        handler = object.__new__(web.ApiHandler)
        handler.backend = backend
        handler._principal = SimpleNamespace(user_id='u', credential_id='one')
        reads = []
        for p in ('one', 'two'):
            rows = [dict(id='t%02d' % i, assignee='me', review_state='none') for i in reversed(range(7))]
            if p == 'two':
                rows[0]['review_state'] = 'changes-requested'
            reads.append(({'id': p}, [], {'items': rows}))
        answer = handler._me_work_details(reads, 'me')
        self.assertEqual(groups, [('two', ['t06', 't00', 't01']),
                                  ('one', ['t%02d' % i for i in range(7)])])
        self.assertEqual(len(answer), 9)
        self.assertNotIn(('one', 't02'), answer)
        self.assertEqual(list(answer)[0], ('two', 't06'))
        self.assertEqual(answer['one', 't03']['waiting_since'], 't03')
        self.assertNotIn(('detail:t02', 'one'), handler._request_reads)
        handler._me_work_details(reads, 'me')
        self.assertEqual([p for p, _ in groups], ['two', 'one', 'one'])

    def test_old_endpoint_and_malformed_sibling(self):
        backend = object.__new__(web.EndpointBackend)
        backend.actor_namespace = 'web'
        brief = {'review': {'pending_requests': [{'item': 'r'}]}}
        backend._run = Mock(return_value=brief)
        expected = backend.task_details('pp', ['a', 'b'])
        self.assertEqual(backend._run.call_count, 2)
        backend._run = Mock(return_value={'overview_briefs':
                                         {'a': json.dumps(brief), 'bad': '{', 'b': json.dumps(brief)}})
        self.assertEqual(backend.task_details('pp', ['a', 'bad', 'b']), expected)
        self.assertEqual(backend._run.call_count, 1)
        self.assertEqual(expected['b']['pending_request_ids'], ['r'])

    def test_legacy_first_refusal_does_not_suppress_other_tasks(self):
        backend = object.__new__(web.EndpointBackend)
        backend.actor_namespace = 'web'
        backend._run = Mock(side_effect=[web.not_found('Task not found'), {'review': {}}])
        self.assertEqual(list(backend.task_details('pp', ['gone', 'present'])), ['present'])
        backend._run = Mock(side_effect=web.uncertain('Unavailable'))
        with self.assertRaises(web.HttpError):
            backend.task_details('pp', ['a', 'b'])
        backend._run.assert_called_once()

    def test_generation_changes_or_absence_discard_rows(self):
        path = Path('projects/pp')
        cache = {}
        snapshots = [dict(rows=[{'id': i}], generation=g)
                     for i, g in enumerate(('one', 'two', None, None))]
        with patch('read_cache.cached_export_snapshot', side_effect=snapshots) as fetch, \
                patch('read_cache.project_generation', side_effect=['one', 'two', None]), \
                patch('lifecycle.read_event_rows', side_effect=lambda run, rows: rows) as classify:
            seen = [briefing._overview_rows(path.parent.parent, path, None, cache)[0]['id']
                    for _ in range(5)]
        self.assertEqual(seen, [0, 0, 1, 2, 3])
        self.assertEqual(fetch.call_count, 4)
        self.assertEqual(classify.call_count, 5)


@unittest.skipUnless(helpers.fixture.endpoint and helpers.fixture.BD, 'requires POSIX and real bd')
class CanonicalTests(helpers.RulesHelpers, unittest.TestCase):
    def test_kept_export_full_brief_parity_and_independent_refusals(self):
        import endpoint
        import read_cache
        a, b = self.task('First', 'worker'), self.task('Second')
        self.contribute(a, 'worker')
        config = endpoint.AuthorityConfig(str(self.root / 'http-state.json'), service_namespace='web')
        def request(t):
            return dict(project='pp', action='brief', actor='web/read',
                        args=[t, '--json', '--no-scores', '--items-limit', '1'], attachments={})
        def call(r):
            return endpoint.execute(self.root, r, authority_config=config)
        expected = {t: call(request(t))['stdout'] for t in (a, b)}
        group = dict(request(a), overview_tasks=[a, 'pp-absent', b])
        with patch.object(read_cache, 'project_generation', return_value='a'*32):
            read_cache.cached_export_rows(self.root, self.project, lambda args: self.r.bd(*args).stdout)
            with patch.object(read_cache, '_miss', side_effect=AssertionError('extra export')), \
                    patch.object(endpoint, 'guarded_write', wraps=endpoint.guarded_write) as gate:
                reply = call(group)
        self.assertEqual(json.loads(reply['stdout'])['overview_briefs'], expected)
        self.assertEqual([c.args[1]['args'][0] for c in gate.call_args_list], [a, 'pp-absent', b])
        with self.assertRaises(ValueError):
            call(dict(group, overview_tasks=[a]*11))
        with self.assertRaises(ValueError):
            endpoint.execute(self.root, dict(group, actor='reader'))


if __name__ == '__main__':
    unittest.main()
