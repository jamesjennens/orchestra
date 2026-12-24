"""merge-acquire takes the slot only for ONE native row with the EXACT task id (kittrial-jszp).

bd resolves any unique substring of an id. Before this fix a request naming a substring
of a held or unapproved task's id found no export row, so the hold and approval checks
saw ``issue=None`` and passed, and ``bd show <substring>`` then resolved the real task,
so the slot was taken and the context written with the substring as ``task``.

Every refusal here is checked against the fixture's call log: a refusal judged on the
export makes NO ``merge-slot`` call at all; a refusal judged on the ``bd show`` row (read
after the slot check, as before) makes no ``merge-slot acquire`` call. Neither writes
``.merge-context.json``.
"""
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch

import coordination
import http_authority
import http_service
import review_workflow
import test_endpoint_guard as endpoint_fixture
import test_http_review_fixes as http_fixture
import test_review_verification_holds as review_fixture


TASK = 'sample-task'
SUBSTRING = 'sample'


class Native:
    """A fake bd. ``show`` answers what bd would resolve; every call is logged."""

    def __init__(self):
        self.rows = [review_fixture.row(TASK)]
        self.shown = None          # None: bd resolves the request to the export's rows
        self.calls = []
        self.holder = None

    def __call__(self, args):
        self.calls.append(list(args))
        if args == ['export', '--all']:
            return ''.join(json.dumps(row) + '\n' for row in self.rows)
        if args[:2] == ['show', 'pp-merge-slot']:
            return json.dumps([dict(id='pp-merge-slot', labels=['gt:slot'],
                                    status='in_progress' if self.holder else 'open')])
        if args[0] == 'show':
            if self.shown is not None:
                return json.dumps(self.shown)
            # bd's own resolution: an exact id, else a unique substring of one.
            exact = [row for row in self.rows if row['id'] == args[1]]
            return json.dumps(exact or [row for row in self.rows if args[1] in row['id']][:1])
        if args[0] == 'list':
            return '[]'
        if args[:2] == ['merge-slot', 'check']:
            return json.dumps(dict(available=self.holder is None, holder=self.holder, waiters=[]))
        if args[:2] == ['merge-slot', 'acquire']:
            self.holder = args[args.index('--holder') + 1]
            return json.dumps(dict(acquired=True, holder=self.holder))
        raise AssertionError(args)

    def slot_calls(self):
        return [call for call in self.calls if call[0] == 'merge-slot']


class ExactTaskTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        self.native = Native()
        self.writes = []
        original = coordination.atomic

        def record_write(path, value):
            self.writes.append(path.name)
            return original(path, value)

        writer = patch.object(coordination, 'atomic', record_write)
        writer.start()
        self.addCleanup(writer.stop)

    def acquire(self, task, **settings):
        payload = dict(operation='merge-acquire', task=task, target='main')
        return coordination.apply_native(payload, 'alice', self.native, self.project, **settings)

    def assert_nothing_written(self):
        self.assertNotIn(['merge-slot', 'acquire', '--holder', 'alice', '--json'], self.native.calls)
        self.assertIsNone(self.native.holder)
        self.assertEqual(self.writes, [])
        self.assertFalse((self.project / '.merge-context.json').exists())

    def assert_refused(self, task, before_slot=True, **settings):
        with self.assertRaises(review_workflow.CoordinatorRuleRefusal) as refusal:
            self.acquire(task, **settings)
        self.assertIn(task, str(refusal.exception))
        self.assertIn('must be exact', str(refusal.exception))
        if before_slot:
            self.assertEqual(self.native.slot_calls(), [])
        self.assert_nothing_written()
        return refusal.exception

    # -- brief item 1: refused with zero writes -------------------------------
    def test_substring_of_held_task(self):
        issue, _ = review_fixture.chain(TASK)
        self.native.rows = [issue]
        self.assert_refused(SUBSTRING, operators=[review_fixture.OPERATOR])

    def test_substring_of_unapproved_task_with_independent_approval(self):
        issue, _ = review_fixture.chain(TASK, approved=False, hold=False)
        self.native.rows = [issue]
        self.assert_refused(SUBSTRING, independent_approval=True)

    def test_substring_of_unheld_task_even_when_show_echoes_it(self):
        # The export row lookup itself must be exact: bd answering with the requested id
        # does not make a substring of another task's id that task.
        self.native.shown = [review_fixture.row(SUBSTRING)]
        self.assert_refused(SUBSTRING)

    def test_missing_id(self):
        self.native.rows = []
        self.native.shown = [review_fixture.row(TASK)]
        self.assert_refused(TASK)

    def test_duplicated_row(self):
        self.native.rows = [review_fixture.row(TASK), review_fixture.row(TASK)]
        self.native.shown = [review_fixture.row(TASK)]
        self.assert_refused(TASK)

    def test_duplicated_row_with_independent_approval(self):
        self.native.rows = [review_fixture.row(TASK), review_fixture.row(TASK)]
        self.native.shown = [review_fixture.row(TASK)]
        self.assert_refused(TASK, independent_approval=True)

    def test_malformed_row_keeps_its_refusal(self):
        self.native.rows = [dict(id=TASK, malformed=True, error='unreadable row')]
        with self.assertRaises(review_workflow.CoordinatorRuleRefusal) as refusal:
            self.acquire(TASK)
        self.assertIn('until an operator repairs the row', str(refusal.exception))
        self.assertEqual(self.native.slot_calls(), [])
        self.assert_nothing_written()

    # -- the bd show row must BE the task ------------------------------------
    def test_show_must_return_exactly_the_task(self):
        for shown in ([review_fixture.row('other-task')], [], [review_fixture.row(TASK)] * 2):
            with self.subTest(shown=[row.get('id') for row in shown]):
                self.native.calls.clear()
                self.native.shown = shown
                self.assert_refused(TASK, before_slot=False)
                self.assertEqual(self.native.slot_calls(), [['merge-slot', 'check', '--json']])

    # -- brief item 2: the exact id of an unheld task still acquires ----------
    def test_exact_unheld_task_acquires(self):
        result = self.acquire(TASK)
        self.assertTrue(result['acquired'])
        self.assertEqual(self.native.holder, 'alice')
        self.assertEqual(self.writes, ['.merge-context.json'])
        context = json.loads((self.project / '.merge-context.json').read_text())
        self.assertEqual(context, dict(holder='alice', task=TASK, target='main'))
        self.assertEqual(result['context'], context)

    # -- J-02: the refusal names the caller's id, bounded --------------------
    def test_refusal_echoes_a_bounded_id(self):
        self.native.rows = [review_fixture.row(TASK)]
        for task in ('x' * 5000, ['y' * 5000]):
            with self.subTest(length=len(str(task))):
                self.writes.clear()
                self.native.calls.clear()
                with self.assertRaises(review_workflow.CoordinatorRuleRefusal) as refusal:
                    self.acquire(task)
                message = str(refusal.exception)
                self.assertIn('must be exact', message)
                self.assertLess(len(message), 500)
                self.assertNotIn('x' * 200, message)
                self.assertNotIn('y' * 200, message)
                self.assertEqual(self.native.slot_calls(), [])
                self.assert_nothing_written()

    # -- J-03: near misses of the exact id are refused with zero writes -------
    def test_near_miss_ids_are_refused_before_the_slot(self):
        self.native.rows = [review_fixture.row(TASK)]
        for near in ('Sample-Task', ' sample-task', 'sample-task ', 'sample-task\n', 'sаmple-task'):
            with self.subTest(task=near):
                self.writes.clear()
                self.native.calls.clear()
                with self.assertRaises(review_workflow.CoordinatorRuleRefusal) as refusal:
                    self.acquire(near)
                self.assertIn('must be exact', str(refusal.exception))
                self.assertEqual(self.native.slot_calls(), [])
                self.assert_nothing_written()

    # -- J-04: each acquire reads the export once, however many blocks judge it --
    def test_independent_approval_reads_the_export_once(self):
        issue, _ = review_fixture.chain(TASK, hold=False)
        self.native.rows = [issue]
        result = self.acquire(TASK, independent_approval=True, operators=[review_fixture.OPERATOR])
        self.assertTrue(result['acquired'])
        self.assertEqual(self.native.calls.count(['export', '--all']), 1)

    # -- brief item 3: the web route ------------------------------------------
    def web(self):
        # The HTTP harness of NativeWebSlotTests.web (tests/test_web_merge_slot.py), with the
        # endpoint run in process and bd replaced by the fake, as EarlySlotBindingTests in
        # the same module patches endpoint.native.run.
        root = self.project
        self.project = root / 'projects' / 'pp'
        (self.project / '.beads').mkdir(parents=True)
        (self.project / '.beads' / 'metadata.json').write_text('{}')
        (root / 'deployment.private.json').write_text('{"password":"fixture","port":"1","unit":"none"}')
        native = self.native
        endpoint = endpoint_fixture.endpoint

        def dispatch(argv, env):
            args = argv[argv.index('--actor') + 2:]
            return CompletedProcess(argv, 0, native(args), '')

        class Harness(http_fixture.Harness):
            def make_backend(harness):
                def run(**request):
                    if request['action'] in ('bd', 'setup-status'):
                        return dict(returncode=0, stdout='[]', stderr='')
                    self.assertIn(request['action'], ('web-merge-slot', 'web-lifecycle'))
                    config = http_authority.AuthorityConfig(str(harness.store.path))
                    with patch.object(endpoint.native, 'run', dispatch):
                        return endpoint.execute(root, request, authority_config=config, require_authority=True)
                return http_service.EndpointBackend(sys.executable, endpoint.__file__, str(root),
                                                    service=harness.service, runner=run)

        harness = Harness('runTest')
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        owner = harness.admin_token()
        registered = harness.request('POST', '/v1/projects', dict(project_id='pp', name='Slots'), token=owner)
        self.assertEqual(registered.status, 201, registered.data)
        return harness, owner

    @unittest.skipIf(endpoint_fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_web_route_refuses_substring_of_held_task(self):
        issue, _ = review_fixture.chain(TASK)
        self.native.rows = [issue]
        harness, owner = self.web()
        reply = harness.request('POST', '/v1/projects/pp/merge-slot/acquire',
                                dict(task_id=SUBSTRING, target='main'), token=owner, key='jszp-substring')
        self.assertEqual(reply.status, 409, reply.data)
        self.assertIn('must be exact', reply.data['error']['message'])
        self.assertIn(SUBSTRING, reply.data['error']['message'])
        self.assertIn(['export', '--all'], self.native.calls)
        self.assertEqual(self.native.slot_calls(), [])
        self.assert_nothing_written()

    @unittest.skipIf(endpoint_fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_web_route_exact_task_acquires(self):
        harness, owner = self.web()
        reply = harness.request('POST', '/v1/projects/pp/merge-slot/acquire',
                                dict(task_id=TASK, target='main'), token=owner, key='jszp-exact')
        self.assertEqual(reply.status, 200, reply.data)
        self.assertEqual(self.writes, ['.merge-context.json'])
        self.assertIsNotNone(self.native.holder)

    @unittest.skipIf(endpoint_fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_web_receipt_and_replay_paths_require_one_exact_row(self):
        harness, owner = self.web()

        def take():
            return harness.request('POST', '/v1/projects/pp/merge-slot/acquire',
                                   dict(task_id=TASK, target='main'), token=owner, key='jszp-receipts')

        first = take()
        self.assertEqual(first.status, 200, first.data)
        holder = self.native.holder
        context_path = self.project / '.merge-context.json'
        original = context_path.read_bytes()
        self.writes.clear()
        reserve = harness.service.idempotency_reserve

        def reconcile(principal, project, route, key, body_hash, **options):
            result = reserve(principal, project, route, key, body_hash, **options)
            if result[0] == 'replay':
                return 'reconcile', harness.service._idempotency_key(principal, project, route, key), None
            return result

        def refused():
            self.native.calls.clear()
            reply = take()
            self.assertEqual(reply.status, 409, reply.data)
            self.assertIn('must be exact', reply.data['error']['message'])
            self.assertIn(['export', '--all'], self.native.calls)
            self.assertNotIn('acquire', [call[1] for call in self.native.slot_calls()])
            self.assertEqual(self.writes, [])
            self.assertEqual(self.native.holder, holder)
            self.assertEqual(context_path.read_bytes(), original)

        self.native.rows = [review_fixture.row(TASK), review_fixture.row(TASK)]
        with self.subTest(path='HTTP receipt (http_service replay_check)'):
            refused()
        with patch.object(harness.service, 'idempotency_reserve', side_effect=reconcile):
            with self.subTest(path='cached canonical result (EndpointBackend.invoke)'):
                refused()
            with patch.object(harness.service, 'has_result', return_value=False):
                with self.subTest(path='endpoint journal (slot_identity)'):
                    refused()


if __name__ == '__main__':
    unittest.main()
