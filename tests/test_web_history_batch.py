"""The service may collect canonical pages together without changing a fragment."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing as b
import http_service as web
import test_coordinator_rules_endpoint as helpers
import test_endpoint_authority_block as auth
from test_briefing import PROJECT, TASK, comment, rows, save_cp


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.rows = rows()
        self.backend = object.__new__(web.EndpointBackend)
        self.backend.actor_namespace = 'http'
        self.backend._endpoint = self.endpoint
        self.calls = []
        self.support = True
        direct = patch.object(b, '_direct_history_rows', side_effect=lambda *args: self.rows)
        direct.start()
        self.addCleanup(direct.stop)

    def endpoint(self, action, project, actor, argv, extra=None, **kwargs):
        self.calls.append((argv, extra))
        limit = extra.get('web_history_limit') if self.support and extra else None
        stdout = b.execute(self.path, self.path, project, actor, action, argv, {}, None, web_limit=limit)
        return dict(stdout=stdout, stderr='', returncode=0)

    def read(self, limit=20, offset=0, **kwargs):
        self.calls.clear()
        return self.backend.task_history(PROJECT, TASK, limit, offset, **kwargs)

    def compare(self, *args, **kwargs):
        self.support = False
        old = self.read(*args, **kwargs)
        self.assertTrue(all(extra is None for _, extra in self.calls[1:]))
        self.support = True
        new = self.read(*args, **kwargs)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.dumps(new, ensure_ascii=False), json.dumps(old, ensure_ascii=False))
        return new

    def test_large_comments_old_cursor_and_one_verified_read(self):
        self.rows[0]['comments'] = [comment(i, 'x'*17000) for i in range(22)]
        self.support = False
        first = self.read(order='newest')
        self.assertEqual(len(self.calls), 85)
        self.assertEqual(len(first['items']), 100)
        self.support = True
        with patch.object(b, 'activity_cursor', wraps=b.activity_cursor) as activity:
            self.assertEqual(first, self.read(order='newest'))
            self.assertEqual(len(self.calls), 1)
            activity.assert_called_once()
        args = dict(canonical=first['canonical_cursor'], order='newest')
        self.support = False
        tail = self.read(**args)
        self.support = True
        with patch.object(b, '_read_history_snapshot', wraps=b._read_history_snapshot) as load, \
                patch.object(b, 'content_hash', wraps=b.content_hash) as hashed:
            self.assertEqual(tail, self.read(**args))
            self.assertEqual(len(self.calls), 1)
            load.assert_called_once()
            self.assertEqual(sum('entry_digests' in c.args[0] for c in hashed.call_args_list), 1)
        file, = (self.path / '.history-snapshots').glob('*.json')
        file.write_text(file.read_text().replace('xxxx', 'yyyy', 1))
        with self.assertRaisesRegex(ValueError, 'integrity mismatch'):
            self.read(**args)

    def test_whole_second_step_charges_headroom_per_entry(self):
        self.rows[0]['comments'] = [comment('%03d' % i, '界') for i in range(21)]
        argv = [TASK, '--whole', '--whole-budget', '50000', '--json']
        with patch.object(b, 'history_page', wraps=b.history_page) as step:
            answer = self.endpoint('history', PROJECT, 'http/read', argv, extra={'web_history_limit': 21})
        entries = json.loads(answer['stdout'])['entries']
        self.assertEqual(len(entries), 21)
        self.assertEqual(step.call_count, 2)
        used = sum(len(json.dumps(item, ensure_ascii=False).encode()) for item in entries[:20])
        self.assertEqual(step.call_args.kwargs['whole_page_bytes'], 50000 - used - 20*64)

    def test_whole_budget_over_limit_and_resume(self):
        self.rows[0]['comments'] = [comment('%03d' % i, 'x'*24000) for i in range(30)]
        page = self.compare(100, whole=True)
        self.assertTrue(page['canonical_cursor'])
        self.compare(100, whole=True, canonical=page['canonical_cursor'])
        self.rows[0]['comments'] = [comment('%03d' % i, 'tiny') for i in range(20)]
        self.rows[0]['comments'].extend([comment('900', 'x'*65537), comment('901')])
        page = self.compare(100, whole=True)
        self.assertEqual(len(page['items']), 20)
        refused = self.compare(100, whole=True, canonical=page['canonical_cursor'])
        self.assertTrue(refused['over_limit'])
        self.assertTrue(refused['over_limit_entry']['skip_cursor'])

    def test_filters_unicode_recent_offset_and_checkpoints(self):
        save_cp(self.rows, 'cp')
        self.rows[0]['comments'].extend(comment('z%02d' % i, '漢😀"\\\n'*45) for i in range(48))
        for opts in (dict(order='oldest', kind='comment'), dict(recent=True),
                     dict(order='newest', since='2025-01-01T00:00:00Z'),
                     dict(since_checkpoint=True), dict(since_my_checkpoint=True, my_actor='alice/session'),
                     dict(kind='event'), dict(whole=True, order='newest')):
            with self.subTest(opts=opts):
                self.compare(33, 2, **opts)

    def test_legacy_500_step_stop_is_one_call_and_keeps_the_next_fragment(self):
        self.rows[0]['comments'] = [comment('long', 'a'*2000013)]
        first = self.read(1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(first['items']), 500)
        self.assertTrue(first['items'][-1]['continued'])
        tail = self.read(1, canonical=first['canonical_cursor'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(tail['items'][0]['body_offset'], 2000000)
        self.assertEqual(tail['items'][0]['body'], 'a'*13)
        self.assertIsNone(tail['canonical_cursor'])

    def test_previous_positional_arguments_and_keyword_only_collection(self):
        args = (self.path, self.path, PROJECT, 'reader', 'history', [TASK, '--json'], {}, None,
                None, None, True, None, None, None, None, None, None, None, None, None)
        self.assertNotIn('web_history', json.loads(b.execute(*args)))
        self.assertTrue(json.loads(b.execute(*args, web_limit=1))['web_history'])
        with self.assertRaises(TypeError):
            b.execute(*args, 1)

    def test_invalid_cli_sizes_keep_the_same_refusal_in_web_collection(self):
        for option in ('--recent', '--last', '--limit'):
            for value in ('-5', '0', '21', '999'):
                argv = [TASK, '--json', option, value]
                with self.subTest(argv=argv):
                    with self.assertRaises(ValueError) as cli:
                        self.endpoint('history', PROJECT, 'http/read', argv)
                    with self.assertRaises(ValueError) as web_error:
                        self.endpoint('history', PROJECT, 'http/read', argv, extra={'web_history_limit': 5})
                    self.assertEqual(str(cli.exception), str(web_error.exception))

    def test_cli_uses_one_canonical_body_budget(self):
        self.rows[0]['comments'] = [comment('1', 'a'*9000)]
        first = json.loads(self.endpoint('history', PROJECT, 'http/read', [TASK, '--json'])['stdout'])
        self.assertNotIn('web_history', first)
        self.assertEqual(len(first['entries'][0]['body']), 4000)
        self.assertTrue(first['entries'][0]['continued'])
        self.assertEqual(b.untoken(first['next_cursor'])['offset'], 4000)

    @unittest.skipUnless(sys.platform == 'linux', 'POSIX endpoint')
    def test_exact_endpoint_wire_bound_and_http_refusal(self):
        import endpoint
        reply = dict(stdout='é"\\\n'*80, stderr='', returncode=0)
        size = len((json.dumps(reply, ensure_ascii=False)+'\n').encode())
        with patch.object(endpoint, 'WEB_HISTORY_BYTES', size):
            self.assertIs(endpoint._bounded_web_history(reply), reply)
        with patch.object(endpoint, 'WEB_HISTORY_BYTES', size-1):
            answer = endpoint._bounded_web_history(reply)
        self.assertLess(len((json.dumps(answer, ensure_ascii=False)+'\n').encode()), size-1)
        with patch.object(self.backend, '_endpoint', return_value=answer) as call, \
                self.assertRaises(web.HttpError) as error:
            self.read()
        self.assertEqual(error.exception.status, 413)
        call.assert_called_once()


@auth.POSIX
class HistoryEnvelopeTests(auth.EndpointHarness):
    def setUp(self):
        super().setUp()
        self.request = dict(project=auth.PROJECT, action='history', actor='http/read',
                            args=[auth.TASK, '--json'], attachments={}, web_history_limit=5)

    def test_only_web_reads_or_live_caller_authority(self):
        import endpoint
        import jjbp_interface_drafts
        for fields, options in ((dict(operation_id='op'), {}), (dict(actor='reader'), {}),
                                (dict(action='brief'), {}), ({}, dict(frame=b'frame')),
                                ({}, dict(key_projects={'pp'})), ({}, dict(require_authority=True)),
                                # A-KS34-05 (M-C6, M-C7): a confined key, and a service read naming an authority.
                                ({}, dict(key_principal='alice')), (dict(authority='bad'), {}),
                                ({}, dict(_jjbp_wrapper=jjbp_interface_drafts.running_program_file()))):
            with self.subTest(fields=fields, options=options), self.assertRaisesRegex(ValueError, 'web history'):
                endpoint.execute(self.root, dict(self.request, **fields), self.config, **options)
        self.assertEqual(self.tracker.calls, [])
        request = dict(self.request, actor=auth.OWNER, args=[auth.TASK, '--json', '--since-my-checkpoint'])
        block = auth.session_block(auth.OWNER, 'read')
        reply = self.web(request, block)
        self.assertEqual(reply['returncode'], 0, reply)
        self.assertTrue(json.loads(reply['stdout'])['web_history'])
        self.state['sessions'][block['session_hash']]['revoked'] = True
        self.save()
        self.assertNotEqual(self.web(request, block)['returncode'], 0)

    def test_bad_collection_envelopes_fail_before_project_lookup(self):
        import endpoint
        # An invalid collection must be refused even when there is no project
        # to look up. The successful reads are covered on a real tracker below.
        for config, limit in ((None, 1), (self.config, 0), (self.config, 10001)):
            with self.subTest(config=config, limit=limit), self.assertRaisesRegex(ValueError, 'Invalid web history'):
                endpoint.execute(self.root, dict(self.request, project='missing', web_history_limit=limit), config)

    def test_endpoint_bounds_even_one_piece_that_cannot_fit(self):
        import endpoint
        with patch.object(endpoint, 'WEB_HISTORY_BYTES', 256):
            answer = endpoint.execute(self.root, self.request, self.config)
        self.assertEqual(json.loads(answer['stdout']), {'web_history_too_large': 256})

    def test_failed_history_answer_is_not_replaced_by_size_refusal(self):
        import endpoint
        failure = dict(returncode=2, stdout='', stderr='failure'*100)
        with patch.object(endpoint, 'guarded_write', return_value=failure), patch.object(endpoint, 'WEB_HISTORY_BYTES', 256):
            self.assertIs(endpoint.execute(self.root, self.request, self.config), failure)


@unittest.skipUnless(helpers.fixture.endpoint and helpers.fixture.BD, 'requires POSIX and real bd')
class ProjectHistoryTests(helpers.RulesHelpers, unittest.TestCase):
    def setUp(self):
        super().setUp()
        import endpoint
        self.config = endpoint.AuthorityConfig(str(self.root / 'http-state.json'), service_namespace='web')
        self.task_id = self.task('History boundary')
        self.request = dict(project='pp', actor='web/read', action='history', attachments={},
                            args=[self.task_id, '--json'], web_history_limit=1)

    def test_collection_requires_service_configuration(self):
        import endpoint
        with self.assertRaisesRegex(ValueError, 'Invalid web history collection'):
            endpoint.execute(self.root, self.request)
        self.assertEqual(endpoint.execute(self.root, self.request, self.config)['returncode'], 0)

    def test_collection_requires_bounded_integer(self):
        import endpoint
        for limit in (0, 10001, True, '1', None):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, 'Invalid web history collection'):
                endpoint.execute(self.root, dict(self.request, web_history_limit=limit), self.config)
        for limit in (1, 10000):
            reply = endpoint.execute(self.root, dict(self.request, web_history_limit=limit), self.config)
            self.assertTrue(json.loads(reply['stdout'])['web_history'])

    def test_one_oversize_piece_reaches_the_endpoint_cap(self):
        import endpoint
        added = self.r.bd('comments', 'add', self.task_id, 'x'*4000)
        self.assertEqual(added.returncode, 0, added.stderr)
        with patch.object(endpoint, 'WEB_HISTORY_BYTES', 1024):
            reply = endpoint.execute(self.root, self.request, self.config)
        self.assertEqual(json.loads(reply['stdout']), {'web_history_too_large': 1024})


if __name__ == '__main__':
    unittest.main()
