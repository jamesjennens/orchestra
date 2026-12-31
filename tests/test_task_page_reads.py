"""The service request shape, one complete carry, and parallel browser reads."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import briefing as b
import http_service as web
import web_lifecycle
import test_endpoint_authority_block as auth
from test_task_projection import PROJECT, TASK, fixture


class Page(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node unavailable')
    def test_parallel_history_waits_for_acceptance(self):
        result = subprocess.run(['node', str(ROOT / 'tests/web_task_overlap.mjs')],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_minimal_project_skips_waits_only(self):
        handler = object.__new__(web.ApiHandler)
        handler.backend = Mock()
        handler.service = Mock()
        handler._project = Mock()
        handler._usable = lambda p: dict(p)
        handler.service.project_view.return_value = dict(id=PROJECT, name='Sample')
        handler._claiming_state = handler._guidance_can_coordinate = handler._may_set_agent_approval = Mock()
        handler._project_overdue_summary = Mock(return_value={'total': 2})
        ctx = SimpleNamespace(principal=object(), params=dict(pid=PROJECT))
        handler.headers = {}
        _, original = handler.project_get(ctx)
        handler.headers = {'Prefer': 'return=minimal'}
        _, compact = handler.project_get(ctx)
        self.assertEqual(original.pop('overdue_escalations'), {'total': 2})
        self.assertEqual(original, compact)
        handler._project_overdue_summary.assert_called_once()
        self.assertEqual(handler._project.call_count, 2)

    def test_page_has_one_brief_and_no_export(self):
        data = fixture()
        reduced = data[:3] + [data[-1]]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'projects' / PROJECT
            path.mkdir(parents=True)
            backend = object.__new__(web.EndpointBackend)
            backend.actor_namespace = 'http'
            backend._actor_names = lambda *args: {}
            calls = []
            def run(argv):
                calls.append(argv[0])
                return ''.join(json.dumps(r)+'\n' for r in data)
            run.lifecycle_project = path
            def endpoint(action, project, actor, args, *rest, extra=None, **kwargs):
                if action == 'bd':
                    self.assertEqual(args[0], 'show')
                    return dict(returncode=0, stdout=json.dumps([data[0]]), stderr='')
                calls.append(action)
                options = {}
                if extra and extra.get('web_brief_items'):
                    options['web_items'] = True
                stdout = b.execute(root, path, PROJECT, actor, action, args, {}, run,
                                   web_limit=(extra or {}).get('web_history_limit'), **options)
                return dict(stdout=stdout, returncode=0, stderr='')
            backend._endpoint = endpoint
            with patch.object(b, '_direct_task_rows', return_value=reduced, create=True), \
                    patch.object(b, '_direct_history_rows', return_value=data[:3]):
                result = backend.task_brief(PROJECT, TASK)
                self.assertEqual(len(result['checkpoint']['open_items']), 10)
                self.assertEqual(len(result['carry_open_items']), 12)
                self.assertEqual(len(result['checkpoint']['pointer_items']), 12)
                self.assertTrue(backend.task_history(PROJECT, TASK, 20, 0)['items'])
                self.assertTrue(web_lifecycle.read(TASK, 'reader', run, path)['facts'])
            self.assertEqual(calls.count('brief'), 1)
            self.assertEqual(calls.count('export'), 0)

    def test_signoff_uses_the_same_journals_with_a_direct_row(self):
        import inspect
        import review_standards
        from lifecycle import host_snapshot
        read = review_standards._load_single_issue_from_run
        self.assertIn('selected', inspect.signature(read).parameters)
        run = Mock(spec=[], side_effect=AssertionError('unexpected export'))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            selected = fixture()[:3]
            rows, issue = read(run, TASK, path, selected=selected)
            self.assertEqual(rows.web_lifecycle_mark_directory, str(path))
            self.assertEqual(issue, b.task_row(host_snapshot(selected, project=path), TASK))
            run.assert_not_called()


@auth.POSIX
class WebItems(auth.EndpointHarness):
    """Only the web service's own endpoint is asked for all open items in one answer (M-P8)."""

    def asked(self, request=None, **options):
        import endpoint
        seen = []

        def execute(*args, **kwargs):
            seen.append(kwargs['web_items'])
            return '{}\n'
        request = dict(dict(project=auth.PROJECT, actor='reader', action='brief', args=[auth.TASK, '--no-standards'],
                            attachments={}, web_brief_items=True), **(request or {}))
        with patch.object(b, 'execute', side_effect=execute), \
                patch.object(endpoint, 'key_principal_refusal', return_value=None):
            answer = endpoint.execute(self.root, request, **options)
        self.assertEqual(answer['returncode'], 0, answer)
        [value] = seen
        return value

    def test_a_key_or_a_host_route_never_gets_the_web_items(self):
        self.assertIs(self.asked(authority_config=self.config), True)
        for options in (dict(), dict(authority_config=self.config, key_projects={auth.PROJECT}),
                        dict(authority_config=self.config, key_principal='alice'),
                        dict(key_projects={auth.PROJECT}, key_principal='alice')):
            with self.subTest(options=sorted(options)):
                self.assertIs(self.asked(**options), False)
        for value in (1, 'true', None, False):
            with self.subTest(value=value):
                self.assertIs(self.asked(dict(web_brief_items=value), authority_config=self.config), False)


if __name__ == '__main__':
    unittest.main()
