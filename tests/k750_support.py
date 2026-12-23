"""Shared fixtures for the kittrial-5bb.750 slice 2 tests (not a test module itself).

The one instrumented runner of PLAN-k750-r11 §5 ("The probe counter"): a fake bd that
counts task exports, ``show <task>``, slot-specific probes (``merge-slot …`` and
``show <slot-id>``) and native takes (``merge-slot acquire``) separately, plus a spy on
the three ways ``.merge-context.json`` is opened (``web_merge_slot._read_context``,
``coordination._load_host_json`` and ``coordination.atomic``). "Zero slot reads" means
the last three counters are zero; exports are allowed.

The endpoint runs in this process with ``endpoint.native.run`` replaced by the fake, as
tests/test_merge_acquire_exact_id_jszp.py does, so no real bd is needed and nothing skips
for want of one. ``endpoint`` imports fcntl (POSIX-only); callers skip on ``endpoint is None``.
"""
import contextlib
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import coordination
import web_merge_slot
import test_review_verification_holds as review_fixture

try:
    import endpoint
except ImportError:  # pragma: no cover - endpoint needs fcntl (POSIX)
    endpoint = None

TASK = 'pp-task'
SLOT = 'pp-merge-slot'
COMMIT_1 = review_fixture.COMMIT_1          # 'a' * 40: the approved head of chain()
COMMIT_2 = review_fixture.COMMIT_2          # 'f' * 40
OPERATOR = review_fixture.OPERATOR          # 'coordinator': the chain's own operator
CONTEXT = '.merge-context.json'
GATE = '.merge-gate.json'
MARK = '(kittrial-5bb.750)'


def chain(task=TASK, **options):
    """A review chain on a fresh row; approved and unheld unless told otherwise."""
    options.setdefault('hold', False)
    issue, contribution = review_fixture.chain(task, **options)
    return issue


class Native:
    """A fake bd with the slice's probe counter. Every call is logged."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.holder = None
        self.slot_exists = True
        self.slot_damaged = False
        self.calls = []

    # -- the counter -------------------------------------------------------
    def exports(self):
        return sum(1 for call in self.calls if call[:2] == ['export', '--all'])

    def task_shows(self):
        return sum(1 for call in self.calls if call[:1] == ['show'] and call[1:2] != [SLOT])

    def slot_probes(self):
        return sum(1 for call in self.calls
                   if call[:1] == ['merge-slot'] or call[:2] == ['show', SLOT])

    def takes(self):
        return sum(1 for call in self.calls if call[:2] == ['merge-slot', 'acquire'])

    # -- bd ------------------------------------------------------------------
    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        if args[:2] == ['export', '--all']:
            return ''.join(json.dumps(row) + '\n' for row in self.rows)
        if args[:2] == ['show', SLOT]:
            return json.dumps([dict(id=SLOT, labels=['gt:slot'],
                                    status='in_progress' if self.holder else 'open')])
        if args[:1] == ['show']:
            return json.dumps([row for row in self.rows if row['id'] == args[1]])
        if args[:1] == ['list']:
            return '[]'
        if args[:2] == ['merge-slot', 'check']:
            if not self.slot_exists:
                return json.dumps(dict(error='merge slot not found'))
            if self.slot_damaged:
                return json.dumps(dict(available='perhaps'))
            return json.dumps(dict(id=SLOT, available=self.holder is None, holder=self.holder, waiters=[]))
        if args[:2] == ['merge-slot', 'acquire']:
            self.holder = args[args.index('--holder') + 1]
            return json.dumps(dict(acquired=True, holder=self.holder))
        if args[:2] == ['merge-slot', 'release']:
            self.holder = None
            return json.dumps(dict(released=True))
        raise AssertionError('unexpected native command: %r' % (args,))


class ContextSpy:
    """Counts opens of ``.merge-context.json`` through its three readers and writer."""

    def __init__(self):
        self.opens = []

    @contextlib.contextmanager
    def installed(self):
        read_context = web_merge_slot._read_context
        load_host = coordination._load_host_json
        atomic = coordination.atomic

        def spy(original):
            def wrapper(path, *args, **kwargs):
                if Path(path).name == CONTEXT:
                    self.opens.append((original.__name__, Path(path).name))
                return original(path, *args, **kwargs)
            return wrapper

        with patch.object(web_merge_slot, '_read_context', spy(read_context)), \
                patch.object(coordination, '_load_host_json', spy(load_host)), \
                patch.object(coordination, 'atomic', spy(atomic)):
            yield self


def make_root(directory, operators=('ops',), **rules):
    """An installation root with project ``pp``; returns ``(root, project)``."""
    root = Path(directory)
    project = root / 'projects' / 'pp'
    (project / '.beads').mkdir(parents=True)
    (project / '.beads' / 'metadata.json').write_text('{}')
    (project / '.coordination.lock').touch()
    deployment(root, operators, **rules)
    return root, project


def deployment(root, operators=('ops',), **rules):
    document = {'password': 'fixture', 'port': '1', 'unit': 'none'}
    document['operators'] = list(operators) if isinstance(operators, (list, tuple)) else operators
    document.update(rules)
    (Path(root) / 'deployment.private.json').write_text(json.dumps(document), encoding='utf-8')


def dispatcher(native):
    def dispatch(argv, env, *args, **kwargs):
        rest = argv[argv.index('--sandbox') + 1:]
        if rest[:1] == ['--actor']:
            rest = rest[2:]
        return CompletedProcess(argv, 0, native(rest), '')
    return dispatch


@contextlib.contextmanager
def native_patched(native):
    with patch.object(endpoint.native, 'run', dispatcher(native)):
        yield


def host(root, native, actor, payload, operation_id=None, **extra):
    """One host ``coordinate`` request through ``endpoint.execute`` (raises as the endpoint does)."""
    request = {'project': 'pp', 'actor': actor, 'action': 'coordinate',
               'args': [json.dumps(payload)], 'attachments': {}}
    if operation_id is not None:
        request['operation_id'] = operation_id
    request.update(extra)
    with native_patched(native):
        return endpoint.execute(root, request)


def host_read(root, native, actor, action, args):
    request = {'project': 'pp', 'actor': actor, 'action': action, 'args': list(args), 'attachments': {}}
    with native_patched(native):
        return endpoint.execute(root, request)


def acquire_payload(task=TASK, target='main', head=None):
    payload = {'operation': 'merge-acquire', 'task': task, 'target': target}
    if head is not None:
        payload['head'] = head
    return payload


def write_gate(project, value):
    record = {'schema_version': 1, 'premerge_requires_head': value, 'set_by': 'ops',
              'set_at': '2026-12-23T00:00:00Z', 'set_via': 'host', 'previous': None}
    (Path(project) / GATE).write_text(json.dumps(record), encoding='utf-8')


def web_harness(test, root, native, capture=None):
    """The HTTP harness of tests/test_merge_acquire_exact_id_jszp.py, endpoint in process.

    Returns ``(harness, admin_token)`` with project ``pp`` registered. ``capture`` (a list)
    receives every ``(request, answer)`` the backend's runner sends to the endpoint.
    """
    import http_authority
    import http_service
    import test_http_review_fixes as http_fixture
    dispatch = dispatcher(native)

    class Harness(http_fixture.Harness):
        def make_backend(harness):
            def run(**request):
                if request['action'] in ('bd', 'setup-status'):
                    return dict(returncode=0, stdout='[]', stderr='')
                config = http_authority.AuthorityConfig(str(harness.store.path))
                with patch.object(endpoint.native, 'run', dispatch):
                    answer = endpoint.execute(root, request, authority_config=config, require_authority=True)
                if capture is not None:
                    capture.append((dict(request), answer))
                return answer
            return http_service.EndpointBackend(sys.executable, endpoint.__file__, str(root),
                                                service=harness.service, runner=run)

    harness = Harness('runTest')
    test.addCleanup(harness.doCleanups)
    harness.setUp()
    owner = harness.admin_token()
    registered = harness.request('POST', '/v1/projects', dict(project_id='pp', name='Slots'), token=owner)
    test.assertEqual(registered.status, 201, registered.data)
    return harness, owner


def idempotency_key(key):
    """HTTP keys are 8-128 URL-safe characters: a short test label is padded, the same way each time."""
    return key if key is None or len(key) >= 8 else 'k750-key-' + key


def web_acquire(harness, token, key, task=TASK, target='main', head=None):
    body = {'task_id': task, 'target': target}
    if head is not None:
        body['head'] = head
    return harness.request('POST', '/v1/projects/pp/merge-slot/acquire', body, token=token, key=idempotency_key(key))


def replay_direct(root, native, request, harness):
    """Send a captured web-merge-slot request to the canonical endpoint again (boundary iii)."""
    import http_authority
    config = http_authority.AuthorityConfig(str(harness.store.path))
    with native_patched(native):
        return endpoint.execute(root, dict(request), authority_config=config, require_authority=True)


def store_path(harness):
    return str(harness.store.path)


class Review:
    """A review chain built with the real review writer, one record at a time.

    ``issue`` is the native row; every method returns the new comment id. Operators are
    ``[OPERATOR]`` and verifiers ``[review_fixture.VERIFIER]``, as ``review_fixture.chain``.
    """

    def __init__(self, task=TASK, assignee=review_fixture.AUTHOR):
        self.task = task
        self.issue = review_fixture.row(task, assignee=assignee)
        self.rows = [self.issue]
        self.count = 0
        self.actor = review_fixture.AUTHOR

    def _run(self, argv):
        if argv == ['export', '--all']:
            return ''.join(json.dumps(r) + '\n' for r in self.rows)
        if argv[:3] == ['comments', 'add', self.task]:
            cid = str(len(self.issue['comments']) + 1)
            self.issue['comments'].append(dict(id=cid, text=argv[3], author=self.actor,
                                               created_at='2026-12-23T00:00:%02dZ' % (len(self.issue['comments']) % 60)))
            return json.dumps({'id': cid})
        raise AssertionError('unexpected native command: %r' % (argv,))

    def send(self, operation, actor, **extra):
        import review_workflow as w
        self.count += 1
        payload = dict(schema_version=1, operation=operation, operation_id='%s-%d' % (self.task, self.count),
                       task=self.task,
                       previous=w.project(self.issue, operators=[OPERATOR])['latest_comment_id'], **extra)
        self.actor = actor
        return w.execute(self.rows, self.task, actor, payload, self._run, operators=[OPERATOR],
                         verifiers=[review_fixture.VERIFIER], review_writes=True,
                         ci_gate={'mode': 'off'})['comment_id']

    def contribute(self, commit, supersedes=None, follows=None, author=review_fixture.AUTHOR):
        extra = dict(repository='ssh://git.example/project', commit=commit, base_commit=review_fixture.BASE,
                     delivery=dict(kind='bundle', path='reviewer:/deliveries/r.bundle',
                                   sha256=review_fixture.SHA_1),
                     summary='Implementation and test evidence', supersedes=supersedes)
        if follows is not None:
            extra['follows'] = follows
        return self.send('contribute', author, **extra)

    def approve(self, contribution, actor=review_fixture.REVIEWER):
        return self.send('approve', actor, contribution=contribution, summary='Approved')

    def hold(self, contribution):
        return self.send('hold', OPERATOR, contribution=contribution, reason='Not release-ready')

    def request_changes(self, contribution):
        return self.send('request-changes', review_fixture.REVIEWER, contribution=contribution,
                         items=[dict(id='fix-1', text='Please fix this')])

    def invite(self, contribution):
        return self.send('request-review', review_fixture.AUTHOR, contribution=contribution,
                         reviewer='another-reviewer')

    def withdraw(self, contribution):
        return self.send('withdraw', review_fixture.AUTHOR, contribution=contribution, reason='Not ready')

    def attest_failed(self, contribution, commit):
        return self.send('attest', review_fixture.VERIFIER, contribution=contribution, verdict='failed',
                         commit=commit, base_commit=review_fixture.BASE, method='bundle-verify',
                         reason='The bundle does not verify')

    def void(self, comment_id):
        """An operator void of one review record (recovery's void-record)."""
        import recovery
        from requirements import canonical_bytes
        target = next(c for c in self.issue['comments'] if c['id'] == comment_id)
        self.count += 1
        payload = dict(schema_version=1, operation='void-record', operation_id='void-%d' % self.count,
                       task=self.task, target=comment_id, target_kind='contribution-review',
                       target_sha256=recovery.digest(target['text']), original=target['text'],
                       reason='Void this record', disposition='void', operator=OPERATOR)
        cid = 'void-%d' % self.count
        self.issue['comments'].append(dict(id=cid, text=recovery.PREFIX + canonical_bytes(payload).decode(),
                                           author=OPERATOR, created_at='2026-12-23T01:00:00Z'))
        return cid

    def fork(self, contribution, previous):
        """A conflicting request-changes record forked from ``previous`` (written raw)."""
        import review_workflow as w
        from requirements import canonical_bytes
        self.count += 1
        payload = dict(schema_version=1, operation='request-changes', operation_id='fork-%d' % self.count,
                       task=self.task, previous=previous, contribution=contribution,
                       items=[dict(id='dup', text='Conflicting forked request')])
        cid = 'fork-%d' % self.count
        self.issue['comments'].append(dict(id=cid, text=w.PREFIX + canonical_bytes(payload).decode(),
                                           author='reviewer-2', created_at='2026-12-23T00:30:00Z'))
        return cid

    def void_after_approval(self, contribution):
        """M22's row: an applied contribution-review void AFTER the approval ends it."""
        return self.void(self.fork(contribution, contribution))
