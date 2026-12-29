"""Pinned bd/Dolt endpoint proof, using only disposable synthetic tracker data."""
import json
import errno
import itertools
import os
import subprocess
import unittest
import uuid
try:
    import fcntl
except ImportError:  # Native endpoint tests are skipped on Windows.
    fcntl = None
from unittest import mock

import test_bd_label_aliases as fixture
endpoint = fixture.endpoint


class NativeLifecycleTests(fixture.RealBdLabelAliasTests):
    def target(self):
        result = self.bd('create', 'synthetic lifecycle target', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)['id']

    def no_write(self, args, actor='mallory', regex='lifecycle action.*no native write', **request_fields):
        before = self.export_rows()
        native = subprocess.run
        attempted = []
        def traced(argv, **kw):
            if str(argv[0]) == str(self.bd_path) and len(argv) > 6:
                attempted.append(argv[6])
            return native(argv, **kw)
        with mock.patch.object(endpoint.subprocess, 'run', traced):
            with self.assertRaisesRegex(ValueError, regex):
                endpoint.execute(self.root, dict(project='pp', actor=actor, action='bd', args=args, **request_fields))
        self.assertFalse(set(attempted) & {'create', 'update', 'dep', 'set-state', 'close', 'reopen', 'comments'}, attempted)
        self.assertEqual(self.export_rows(), before)

    def record_facts(self, target, actor='worker-one'):
        from requirements import content_hash
        scope = dict(source_commit='b'*40, integration_commit='', release_id='', environment='synthetic')
        for dimension, value, writer in [('lifecycle-scope', content_hash(scope), actor),
                                          ('implemented', 'passed', actor), ('tested', 'passed', actor),
                                          ('reviewed', 'failed', 'op')]:
            payload = dict(schema_version=1, operation_id='native-revision-'+uuid.uuid4().hex,
                           task=target, actor=writer, dimension=dimension, value=value,
                           scope=scope, evidence=['synthetic revision evidence'], provenance='performed')
            answer = endpoint.execute(self.root, dict(project='pp', actor=writer, action='lifecycle',
                                                       args=[json.dumps(payload)]))
            self.assertEqual(answer['returncode'], 0, answer)

    def test_facts_cannot_be_hidden_by_retyping_or_ephemeral_but_close_is_allowed(self):
        import lifecycle
        target = self.target()
        self.assertEqual(self.raw(['update', target, '--claim', '--json'], actor='worker-one')['returncode'], 0)
        self.record_facts(target)
        for actor in ('worker-one', 'worker-two'):
            for flags in (['--type=event'], ['--ephemeral'], ['--ephemeral=true']):
                self.no_write(['update', target, *flags, '--json'], actor=actor)
        self.assertEqual(self.raw(['close', target, '--json'], actor='worker-one')['returncode'], 0)
        facts = {x['id']: x for x in lifecycle.project_facts(self.export_rows())}
        self.assertEqual(facts[target]['facts']['reviewed']['value'], 'failed')
        self.assertIn(target, lifecycle.trusted_payloads(self.export_rows()))
        brief = endpoint.execute(self.root, dict(project='pp', actor='worker-one', action='brief',
                                                 args=[target, '--json']))
        self.assertEqual(brief['returncode'], 0, brief)

    def _raw_matrix_orders(self, permitted, forbidden):
        """Orders that cover the whole input space of the staged-conversion refusal.

        kittrial-5bb.344: the guard's answer is a function of the row's CURRENT field
        set, not of the path that produced it, so the old 120-permutation matrix spent
        ~2500 native bd processes (~27 minutes) revisiting the same 32 reachable states.
        This drives every reachable set of permitted fields and then every forbidden
        field (so each forbidden write is refused in every state), plus every ORDER of
        the permitted writes (3! for a task, 2! for an event), which is the order
        sensitivity the test exists for. Set ORCHESTRA_RAW_MATRIX=full to run the
        exhaustive permutation matrix instead.
        """
        orders, seen = [], set()
        for size in range(len(permitted) + 1):
            for subset in itertools.combinations(permitted, size):
                order = list(subset) + list(forbidden)
                key = tuple(name for name, _ in order)
                if key not in seen:
                    seen.add(key)
                    orders.append(order)
        for order in itertools.permutations(permitted):
            key = tuple(name for name, _ in order)
            if key not in seen:
                seen.add(key)
                orders.append(list(order))
        return orders

    def test_every_staged_conversion_order_without_scoped_parent(self):
        parent = self.target()
        self.assertFalse(next(r for r in self.export_rows() if r['id']==parent).get('labels'))
        fields = [('title', ['--title=State change: reviewed → passed']),
                  ('description', ['--description=Set reviewed to passed']),
                  ('type', ['--type=event']), ('parent', ['--parent', parent]),
                  ('labels', ['--add-label=reviewed:passed'])]
        # Every reachable field state is attempted with every forbidden write, and every
        # native bd write is still one scalar write at a time with its own export equality
        # and native-writer trace assertion (kittrial-5bb.344; see _raw_matrix_orders).
        full = os.environ.get('ORCHESTRA_RAW_MATRIX') == 'full'
        for initial_type in ('event', 'task'):
            def forbidden(name, initial_type=initial_type):
                return (name=='labels' or (initial_type=='event' and name in ('title', 'description'))
                        or (initial_type=='task' and name=='type'))
            permitted = [field for field in fields if not forbidden(field[0])]
            refusable = [field for field in fields if forbidden(field[0])]
            orders = (itertools.permutations(fields) if full
                      else self._raw_matrix_orders(permitted, refusable))
            for order in orders:
                event = json.loads(self.bd('create', 'ordinary staged row', '-t'+initial_type, '--json').stdout)['id']
                for name, flags in order:
                    with self.subTest(initial_type=initial_type, order=[x[0] for x in order], step=name):
                        if forbidden(name):
                            self.no_write(['update', event, *flags, '--json'])
                        else:
                            answer = self.raw(['update', event, *flags, '--json'])
                            self.assertEqual(answer['returncode'], 0, answer)
        ordinary = self.target()
        for flag in ('--title=State change: reviewed → passed', '--description=Set reviewed to passed'):
            self.assertEqual(self.raw(['update', ordinary, flag, '--json'])['returncode'], 0)
        self.no_write(['update', ordinary, '--type=event', '--json'])
        event = json.loads(self.bd('create', 'ordinary duplicate description event', '-tevent', '--json').stdout)['id']
        answer = self.raw(['update', event, '--description=Set reviewed to passed', '--description=ordinary', '--json'])
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertEqual(json.loads(answer['stdout'])[0]['description'], 'ordinary')
        self.no_write(['update', event, '--description=ordinary', '--description=Set reviewed to passed', '--json'])

    def test_native_target_resolution_multi_id_parent_substring_absence_and_ambiguity(self):
        # Isolate this resolver proof from random IDs in other tests, so `10`
        # really resolves uniquely rather than merely hitting an ambiguity. The
        # nested teardown goes through test_bd_label_aliases.remove_scratch - the
        # retrying helper of kittrial-5bb.209 - which is what the dolt-home write
        # on SIGTERM raced (kittrial-5bb.260: the module used to exit 1 in 10 of
        # 11 runs with TMPDIR on a memory disk before that helper landed).
        class ResolverFixture(NativeLifecycleTests):
            pass
        ResolverFixture.setUpClass()
        try:
            ResolverFixture()._check_native_target_resolution()
        finally:
            ResolverFixture.tearDownClass()

    def _check_native_target_resolution(self):
        target, other = 'pp-plain2', 'pp-plain3'
        for named in (target, other):
            self.assertEqual(self.bd('create', 'ordinary', '--id='+named, '--json').returncode, 0)
        created = self.bd('create', 'State change: reviewed → failed', '--id=pp-fact2',
                          '-tevent', '-dSet reviewed to failed', '--json')
        self.assertEqual(created.returncode, 0, created.stderr)
        fact = json.loads(created.stdout)
        self.assertEqual(self.bd('dep', 'add', fact['id'], target,
                                 '--type=parent-child', '--json').returncode, 0)
        for args in (['update', other, fact['id'], '--status=open'], ['close', other, fact['id']],
                     ['update', fact['id'], '--parent', other],
                     ['update', other, '--parent', fact['id']],
                     # kittrial-5bb.260: a SUBSTRING spelling of the event id names the
                     # event too - the guard judges the row bd finds, not the text.
                     ['update', other, '--parent', fact['id'].rsplit('-', 1)[-1]]):
            self.no_write(args)
        # Explicit native IDs make the unique substring spellings reproducible.
        for suffix in ('7vv.2', '7vv.10'):
            result = self.bd('create', 'State change: tested → failed', '--id=pp-'+suffix,
                             '-tevent', '-dSet tested to failed', '--json')
            self.assertEqual(result.returncode, 0, result.stderr)
        for token, named in (('vv.2', 'pp-7vv.2'), ('10', 'pp-7vv.10')):
            resolved = self.bd('show', token, '--json')
            self.assertEqual(resolved.returncode, 0, resolved.stderr)
            self.assertEqual([r['id'] for r in json.loads(resolved.stdout)], [named])
        # kittrial-5bb.260 F1: a resolution problem NAMES THE TOKEN and carries no
        # lifecycle advice - the old sentence the docs promise, back for typos.
        for args in (['update', 'vv.', '--title=ordinary'],
                     ['update', 'pp-no-such-row', '--title=ordinary']):
            with self.subTest(args=args):
                before = self.export_rows()
                with self.assertRaises(ValueError) as refused:
                    endpoint.execute(self.root, dict(project='pp', actor='mallory',
                                                     action='bd', args=args))
                sentence = str(refused.exception)
                self.assertIn('does not name exactly one task, so the rows this would '
                              'write are not known. Name each task by its id. Nothing '
                              'was written.', sentence)
                self.assertNotIn('lifecycle action', sentence)
                self.assertEqual(self.export_rows(), before)
        # A token that resolves to exactly one EVENT row names no resolution problem:
        # the event refusal answers, with its own sentence.
        for args in (['update', 'vv.2', '--assignee=worker-two'], ['close', '10']):
            with self.subTest(args=args):
                self.no_write(args, regex='lifecycle namespace.*event|editing a lifecycle event')
        self.assertEqual(self.raw(['update', target, other, '--priority=2', '--json'])['returncode'], 0)
        self.assertEqual(self.raw(['update', other, '--parent', target, '--json'])['returncode'], 0)

    def test_dependency_spellings_and_event_scalar_flags(self):
        target = self.target()
        read = self.raw(['dep', 'list', target, '--json'])
        self.assertEqual(read['returncode'], 0, read)
        result = self.bd('set-state', target, 'deployed=failed', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        fact = next(r for r in self.export_rows() if r.get('issue_type')=='event' and
                    r.get('title')=='State change: deployed → failed' and
                    any(d.get('depends_on_id')==target for d in r.get('dependencies', [])))
        for flags in (['--deps', 'parent-child:'+fact['id']], ['--waits-for', fact['id']]):
            self.no_write(['create', 'ordinary new row', *flags, '--json'])
        for args in (['dep', target, '-b', fact['id']], ['dep', target, '--blocks='+fact['id']],
                     ['dep', 'relate', target, fact['id']], ['dep', 'unrelate', target, fact['id']],
                     ['dep', 'remove', fact['id'], target],
                     # kittrial-5bb.260: the two remaining dep-add flag spellings are
                     # asserted too - neither may link a new row to a lifecycle event.
                     ['dep', 'add', target, '--blocked-by='+fact['id']],
                     ['dep', 'add', target, '--depends-on='+fact['id']]):
            self.no_write(args)
        body = json.dumps(dict(issue_id=fact['id'], depends_on_id=target, type='blocks'))
        self.no_write(['dep', 'add', '@attachment:edges', '--json'],
                      attachments={'edges': {'flag': '--file', 'text': body}})
        # kittrial-5bb.260: each scalar write on a lifecycle event row is pinned to
        # ITS OWN sentence - the old three-way alternation accepted any of them.
        for flags, sentence in ((['--status=open'], 'editing a lifecycle event'),
                                (['--assignee=worker-two'], 'editing a lifecycle event'),
                                (['--labels=a,b'], 'unrecognized flag.*--labels=a,b.*no native write'),
                                (['-la', '-lb'], 'unrecognized flag -la.*no native write')):
            with self.subTest(flags=flags):
                self.no_write(['update', fact['id'], *flags],
                              regex=sentence)

    def test_event_assignee_refusal_precedes_an_unreadable_roster(self):
        target = self.target()
        result = self.bd('set-state', target, 'deployed=failed', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        event = next(row for row in self.export_rows() if row.get('issue_type') == 'event' and
                     row.get('title') == 'State change: deployed → failed' and
                     any(d.get('depends_on_id') == target for d in row.get('dependencies', [])))
        with mock.patch.object(endpoint, '_assignment_rosters', return_value=([], None)) as roster:
            for assignee in ('unknown-worker', 'agent_0123456789abcdef'):
                with self.subTest(assignee=assignee):
                    self.no_write(['update', event['id'], '--assignee=' + assignee],
                                  regex='editing a lifecycle event')
            roster.assert_not_called()

    def test_status_defer_persistent_and_creation_references_preserve_fact_visibility(self):
        import lifecycle
        import raw_lifecycle
        target = self.target()
        self.record_facts(target)
        for flags in (['--status=open'], ['--status=in_progress'], ['--status=blocked'],
                      ['--status=deferred'], ['--status=closed'], ['--defer=+1d'], ['--persistent']):
            with self.subTest(flags=flags):
                answer = self.raw(['update', target, *flags, '--json'])
                self.assertEqual(answer['returncode'], 0, answer)
                facts = {x['id']: x for x in lifecycle.project_facts(self.export_rows())}
                self.assertEqual(facts[target]['facts']['reviewed']['value'], 'failed')
        for value in ('tombstone', 'deleted'):
            before = self.export_rows()
            answer = self.raw(['update', target, '--status='+value, '--json'])
            self.assertNotEqual(answer['returncode'], 0, answer)
            self.assertEqual(self.export_rows(), before)
        for verb in ('delete', 'remove', 'tombstone'):
            self.no_write([verb, target], regex='outside the contributor interface')
        self.no_write(['update', target, '--delete'], regex='unrecognized flag.*no native write')
        for flags in (['--deps', 'parent-child:'+target], ['--waits-for', target]):
            answer = self.raw(['create', 'ordinary dependency child', *flags, '--json'])
            self.assertEqual(answer['returncode'], 0, answer)
            child = json.loads(answer['stdout'])
            self.assertFalse(any(raw_lifecycle.reserved_label(v) for v in child.get('labels', [])))
        # kittrial-5bb.260 F1: the inheritance refusal ends with the flag, no advice.
        for flags in ([], ['--no-inherit-labels=false']):
            self.no_write(['create', 'scoped parent child', '--parent', target, *flags],
                          regex='inheriting lifecycle labels requires --no-inherit-labels.'
                                ' Re-run with --no-inherit-labels.')
        answer = self.raw(['create', 'scoped parent child', '--parent', target,
                           '--no-inherit-labels', '-lordinary', '--json'])
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertEqual(json.loads(answer['stdout'])['labels'], ['ordinary'])

    def test_case_space_newline_and_repeated_label_storage(self):
        answer = self.raw(['create', 'ordinary case label', '-lReviewed:passed', '--json'])
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertIn('Reviewed:passed', json.loads(answer['stdout'])['labels'])
        for flags in (['--labels=a,reviewed:passed'], ['-la', '-lreviewed:passed'],
                      ['-l', ' reviewed:passed ']):
            self.no_write(['create', 'reserved label attempt', *flags])
        # A line break is refused before the lifecycle guard, by the reader of list flags.
        self.no_write(['create', 'reserved label attempt', '-l', '\nreviewed:passed'],
                      regex='cannot be read for certain as a list.*Nothing was written')

    def test_incomplete_ambiguous_reads_refuse_and_guard_holds_project_lock(self):
        import raw_lifecycle
        target = self.target()
        for value in ((None, 'incomplete read'), ([], ''),
                      ([{'id': target, 'title': None, 'issue_type': 'task'}], '')):
            with mock.patch.object(endpoint, '_bd_read', return_value=value):
                self.no_write(['update', target, '--title=ordinary'],
                              regex='lifecycle action.*no native write|incomplete read|does not name exactly one task')
        original = raw_lifecycle.guard
        entered = []
        def inspect_lock(*args):
            with (self.project/'.coordination.lock').open('a') as competing:
                with self.assertRaises(OSError) as held:
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIn(held.exception.errno, (errno.EAGAIN, errno.EACCES))
            entered.append(True)
            return original(*args)
        with mock.patch.object(raw_lifecycle, 'guard', inspect_lock):
            answer = self.raw(['update', target, '--priority=2', '--json'])
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertEqual(entered, [True])

    def test_raw_event_and_all_label_aliases_write_nothing(self):
        target = self.target()
        self.no_write(['create', 'State change: reviewed → passed', '-tevent', '--parent', target, '-dSet reviewed to passed'])
        self.no_write(['create', 'ordinary', '--type=event', '--parent='+target, '@attachment:body'],
                      attachments={'body': {'flag': '--body-file', 'text': 'Changed deployed from pending to passed'}})
        for name in ('implemented', 'tested', 'reviewed', 'integrated', 'deployed', 'live-verified', 'lifecycle-scope', 'enabled', 'live'):
            for flag in ('--label=', '--labels=', '-l='):
                self.no_write(['create', 'ordinary', flag+name+':passed'])
            self.no_write(['update', target, '--add-label='+name+':passed'])
        for flag in ('--set-labels', '--remove-label'):
            self.no_write(['update', target, flag, 'reviewed:passed'])

    def test_multistep_conversion_inheritance_and_removal(self):
        target = self.target()
        result = self.bd('create', 'ordinary task', '-dSet reviewed to passed', '--json')
        plain = json.loads(result.stdout)['id']
        self.no_write(['update', plain, '-tevent'])
        event = json.loads(self.bd('create', 'ordinary event', '-tevent', '--json').stdout)['id']
        self.no_write(['update', event, '--title=State change: tested → passed', '--parent', target])
        ordinary = self.target()
        self.no_write(['update', ordinary, event, '-dSet integrated to passed'])
        result = self.bd('set-state', target, 'reviewed=passed', '--reason', 'synthetic legacy fact', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.export_rows()
        fact = next(r for r in rows if r.get('issue_type') == 'event' and r.get('title') == 'State change: reviewed → passed')
        self.no_write(['update', fact['id'], '--title=ordinary'])
        self.no_write(['update', fact['id'], '--type=task'])
        for flags in (['--priority=2'], ['--assignee=mallory'], ['--add-label=ordinary'], ['--notes=ordinary']):
            self.no_write(['update', fact['id'], *flags])
        self.no_write(['dep', 'remove', fact['id'], target])
        # kittrial-5bb.260 F1: the inheritance refusal ends with the flag, no advice.
        for args in (['create', 'child', '--parent', target],
                     ['create', 'child', '--parent', target, '--no-inherit-labels=false']):
            with self.subTest(args=args):
                before = self.export_rows()
                with self.assertRaises(ValueError) as refused:
                    endpoint.execute(self.root, dict(project='pp', actor='mallory',
                                                     action='bd', args=args))
                sentence = str(refused.exception)
                self.assertIn('inheriting lifecycle labels requires --no-inherit-labels.'
                              ' Re-run with --no-inherit-labels.', sentence)
                self.assertNotIn('lifecycle action', sentence)
                self.assertEqual(self.export_rows(), before)
        self.no_write(['update', target, '--set-labels=review-ready'])
        allowed = self.raw(['create', 'child', '--parent', target, '--no-inherit-labels=true', '--json'])
        self.assertEqual(allowed['returncode'], 0, allowed)

    def test_structured_lifecycle_operator_and_ordinary_paths(self):
        from requirements import content_hash
        import lifecycle
        target = self.target()
        scope = dict(source_commit='a'*40, integration_commit='', release_id='', environment='')
        for dimension, value in (('lifecycle-scope', content_hash(scope)), ('tested', 'passed')):
            payload = dict(schema_version=1, operation_id='synthetic-'+dimension, task=target,
                           actor='mallory', dimension=dimension, value=value, scope=scope,
                           evidence=['synthetic evidence'], provenance='performed')
            answer = endpoint.execute(self.root, dict(project='pp', actor='mallory', action='lifecycle', args=[json.dumps(payload)]))
            self.assertEqual(answer['returncode'], 0, answer)
        fact = next(x for x in lifecycle.project_facts(self.export_rows()) if x['id'] == target)
        self.assertEqual(fact['facts']['tested']['value'], 'passed')
        for args in (['update', target, '--add-label=review-ready'], ['update', target, '--description=Discuss Set reviewed to passed'], ['create', 'Discuss State change: reviewed → passed', '-tevent']):
            answer = self.raw(args)
            self.assertEqual(answer['returncode'], 0, answer)
        config = self.root/'deployment.private.json'
        original = config.read_bytes()
        self.addCleanup(config.write_bytes, original)
        document = json.loads(original); document['operators'] = ['op']
        config.write_text(json.dumps(document), encoding='utf-8')
        with mock.patch('raw_lifecycle.guard', side_effect=AssertionError('operator must bypass contributor guard')):
            answer = self.raw(['update', target, '--add-label=reviewed:passed'], actor='op')
            self.assertEqual(answer['returncode'], 0, answer)
            ordinary = self.target()
            for flags in (['--type=event'], ['--type=task'], ['--ephemeral'], ['--persistent']):
                answer = self.raw(['update', ordinary, *flags, '--json'], actor='op')
                self.assertEqual(answer['returncode'], 0, answer)
        self.assertIn('reviewed:passed', next(r for r in self.export_rows() if r['id']==target)['labels'])

    def test_ordinary_worker_flow_with_all_rules_off(self):
        import admin
        import lifecycle
        from requirements import content_hash
        self.assertTrue(all(v is False for v in admin.coordinator_rules(self.root).values()))
        target = self.target()
        for args in (['update', target, '--claim', '--json'],
                     ['comments', 'add', target, 'ordinary progress', '--json'],
                     ['update', target, '--status=blocked', '--json'],
                     ['update', target, '--add-label=review-ready', '--json']):
            answer = self.raw(args, actor='worker')
            self.assertEqual(answer['returncode'], 0, answer)
        brief = endpoint.execute(self.root, dict(project='pp', actor='worker', action='brief',
                                                 args=[target, '--json']))
        cp = dict(schema_version=1, task=target, previous=None,
                  activity_cursor=json.loads(brief['stdout'])['activity_cursor'],
                  source_commit='a'*40, branch='synthetic', intent='ordinary worker flow',
                  acceptance='claim to delivery', summary='synthetic progress',
                  next_action='record facts', open_items=[], resolved=[])
        contribution = dict(schema_version=1, operation='contribute', operation_id='flow-'+target,
                            task=target, previous=None, supersedes=None,
                            repository='https://example.invalid/synthetic', commit='a'*40,
                            base_commit='b'*40, delivery=dict(kind='bundle', path='synthetic:d.bundle',
                                                            sha256='c'*64), summary='synthetic delivery')
        for action, payload in (('checkpoint', cp), ('review', contribution)):
            answer = endpoint.execute(self.root, dict(project='pp', actor='worker', action=action,
                args=[target, '@attachment:body'], attachments={'body': dict(flag='--file', text=json.dumps(payload))}))
            self.assertEqual(answer['returncode'], 0, answer)
        scope = dict(source_commit='a'*40, integration_commit='', release_id='', environment='synthetic')
        for dimension, value in (('lifecycle-scope', content_hash(scope)), ('implemented', 'passed'), ('tested', 'passed')):
            payload = dict(schema_version=1, operation_id='flow-'+target+'-'+dimension, task=target,
                           actor='worker', dimension=dimension, value=value, scope=scope,
                           evidence=['synthetic worker evidence'], provenance='performed')
            answer = endpoint.execute(self.root, dict(project='pp', actor='worker', action='lifecycle', args=[json.dumps(payload)]))
            self.assertEqual(answer['returncode'], 0, answer)
        facts = next(x for x in lifecycle.project_facts(self.export_rows()) if x['id']==target)
        for dimension in ('implemented', 'tested'):
            self.assertEqual(facts['facts'][dimension]['value'], 'passed')

    def test_terminal_event_edits_refuse_before_native_write(self):
        target = self.target()
        result = self.bd('set-state', target, 'reviewed=passed', '--reason', 'synthetic legacy fact', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        fact = next(r for r in self.export_rows() if r.get('issue_type') == 'event'
                    and r.get('title') == 'State change: reviewed → passed')
        ordinary = self.target()
        for command in ('reopen', 'close'):
            for args in ([command, fact['id'], '--json'],
                         [command, '-rsynthetic reason', fact['id'].split('-')[-1]],
                         [command, '--', fact['id']],
                         [command, ordinary, fact['id'], '--json']):
                self.no_write(args)
        self.no_write(['close', '-qf', fact['id']])
        for command, status in (('close', 'closed'), ('reopen', 'open')):
            answer = self.raw([command, ordinary, '--json'])
            self.assertEqual(answer['returncode'], 0, answer)
            self.assertEqual(next(r for r in self.export_rows() if r['id'] == ordinary)['status'], status)
        config = self.root/'deployment.private.json'
        original = config.read_bytes()
        self.addCleanup(config.write_bytes, original)
        document = json.loads(original); document['operators'] = ['op']
        config.write_text(json.dumps(document), encoding='utf-8')
        with mock.patch('raw_lifecycle.guard', side_effect=AssertionError('operator must bypass contributor guard')):
            for command in ('reopen', 'close'):
                answer = self.raw([command, fact['id'], '--json'], actor='op')
                self.assertEqual(answer['returncode'], 0, answer)

    def test_note_file_attachments_on_readable_task_with_large_comments_and_history(self):
        """kittrial-5bb.517: `update TASK --append-notes --file ...` and `--notes -f ...`
        post cleanly on a readable task with >256 KiB of comments, an edited comment, and
        >256 KiB of history, while keeping lifecycle refusals, non-note value-flag attachment
        refusals, and the 20,000-character note bound intact."""
        import admin
        import field_history
        import field_limits
        target = self.target()
        # Populate >256 KiB of comments, an edited comment, and >256 KiB of history revisions.
        big_comment = 'Long comment body from another actor. ' * 7500
        added = endpoint.execute(self.root, dict(
            project='pp', actor='other-actor', action='bd',
            args=['comments', 'add', target, '@attachment:0', '--json'],
            attachments={'0': {'flag': '--file', 'text': big_comment}},
        ))
        self.assertEqual(added['returncode'], 0, added)
        cid = json.loads(added['stdout'])['id']
        admin.sql(
            self.root,
            f"USE pp; UPDATE comments SET text = CONCAT(text, '\\nEdited paragraph.') WHERE id = '{cid}';",
        )
        seed_note = (
            'Earlier note quoting bare entry ids 01a1a6f6-a51e-7000-8000-000000000001 '
            'and c01a1a6f6-a51e-7000-8000-000000000002 in prose.\n'
        ) * 75
        for idx in range(11):
            updated = self.raw(
                ['update', target, '--append-notes', f'Note {idx}:\n{seed_note}', '--json'],
                actor='other-actor',
            )
            self.assertEqual(updated['returncode'], 0, updated)
        hist_out = self.bd('history', target, '--limit', '50', '--json').stdout
        self.assertGreater(len(hist_out.encode('utf-8')), field_history.HISTORY_MAX_BYTES)
        shown = self.raw(['show', target, '--json'], actor='mallory')
        self.assertEqual(shown['returncode'], 0, shown)
        comments_out = self.raw(['comments', target, '--json'], actor='mallory')
        self.assertEqual(comments_out['returncode'], 0, comments_out)
        self.assertGreater(len(comments_out['stdout'].encode('utf-8')), 262144)

        # ~7 KB note quoting task/comment tokens (`pp-x.1-c01...`) via --append-notes --file and -f.
        note_block = (
            'Reproduced on pp-5bb.510-c01a1a35f-317a-7ec6-9f64-e01a71f3312d and '
            'pp-5bb.513-c01a1a519-063f-7a56-988e-4d5e94c8c97b with Dolt SQL.\n'
        ) * 55
        self.assertGreater(len(note_block), 6500)
        for note_flag, att_flag in (('--notes', '--file'), ('--append-notes', '-f')):
            ans = endpoint.execute(self.root, dict(
                project='pp', actor='mallory', action='bd',
                args=['update', target, note_flag, '@attachment:0', '--json'],
                attachments={'0': {'flag': att_flag, 'text': note_block}},
            ))
            self.assertEqual(ans['returncode'], 0, ans)
        row_after = json.loads(self.raw(['show', target, '--json'], actor='mallory')['stdout'])[0]
        self.assertIn('pp-5bb.510-c01a1a35f-317a-7ec6-9f64-e01a71f3312d', row_after['notes'])
        self.assertGreaterEqual(row_after['notes'].count('pp-5bb.510-c01a1a35f-317a-7ec6-9f64-e01a71f3312d'), 110)

        # Lifecycle refusals stay intact alongside a note attachment, and an unreadable row
        # still refuses with "the affected tasks could not be read completely".
        self.no_write(
            ['update', target, '--append-notes', '@attachment:0', '--add-label=reviewed:passed', '--json'],
            attachments={'0': {'flag': '--file', 'text': 'attempt'}},
        )
        with mock.patch.object(endpoint, '_bd_read',
                               return_value=([{'id': target, 'title': None, 'issue_type': 'task'}], '')):
            self.no_write(
                ['update', target, '--append-notes', '@attachment:0', '--json'],
                regex='affected tasks could not be read completely.*no native write',
                attachments={'0': {'flag': '--file', 'text': 'attempt'}},
            )

        # Other value flags followed by a file attachment are refused naming --append-notes and --notes.
        for bad_flag, att_flag in (('--description', '--file'), ('--title', '-f'), ('-d', '--file')):
            self.no_write(
                ['update', target, bad_flag, '@attachment:0', '--json'],
                regex=r'Refusing update: .*only --append-notes and --notes.*Nothing was written\.',
                attachments={'0': {'flag': att_flag, 'text': 'never written'}},
            )

        # Note bound (NOTES_MAX = 20,000): at the bound succeeds; one over is refused before bd runs.
        at_bound = endpoint.execute(self.root, dict(
            project='pp', actor='mallory', action='bd',
            args=['update', target, '--notes', '@attachment:0', '--json'],
            attachments={'0': {'flag': '--file', 'text': 'n' * field_limits.NOTES_MAX}},
        ))
        self.assertEqual(at_bound['returncode'], 0, at_bound)
        self.assertEqual(
            len(json.loads(self.raw(['show', target, '--json'], actor='mallory')['stdout'])[0]['notes']),
            field_limits.NOTES_MAX,
        )
        for args, att in (
            (['update', target, '--append-notes', '@attachment:0', '--json'],
             {'0': {'flag': '--file', 'text': 'n' * (field_limits.NOTES_MAX + 1)}}),
            (['update', target, '--notes=' + ('n' * (field_limits.NOTES_MAX + 1)), '--json'], {}),
            (['create', 'overlong note', '--notes', '@attachment:0', '--json'],
             {'0': {'flag': '-f', 'text': 'n' * (field_limits.NOTES_MAX + 1)}}),
        ):
            self.no_write(args, regex='Task note is too long: at most 20000 characters', attachments=att)


if __name__ == '__main__':
    unittest.main()


class NativeUpdateLabelSpellings(fixture.RealBdLabelAliasTests):
    """kittrial-5bb.260: the ordinary label spellings were native-tested on create
    only; these drive every accepted spelling through update --add-label on a real
    bd and check the labels the row really carries afterwards."""

    def test_every_accepted_add_label_spelling_updates_a_real_row(self):
        created = json.loads(self.bd('create', 'ordinary update target', '--json').stdout)['id']

        def labels_now():
            return next(r for r in self.export_rows() if r['id'] == created).get('labels') or []

        cases = [
            (['--add-label', 'frontend,bug'], {'frontend', 'bug'}),      # comma list
            (['--add-label', 'docs', '--add-label', 'ui'], {'docs', 'ui'}),  # repeated flag
            (['--add-label', ' spaced , tight '], {' spaced ', ' tight '}),  # spaces kept verbatim
            (['--add-label', 'MixedCase'], {'MixedCase'}),               # another case
        ]
        for flags, expected in cases:
            with self.subTest(flags=flags):
                result = endpoint.execute(self.root, {
                    'project': 'pp', 'actor': 'mallory', 'action': 'bd',
                    'args': ['update', created, *flags, '--json']})
                self.assertEqual(result['returncode'], 0, result)
                self.assertTrue(expected <= set(labels_now()), labels_now())
        # A leading newline is NOT an accepted spelling here: bd itself drops the empty
        # first line and writes the label, and the kit refuses the value before it runs bd.
        before = labels_now()
        with self.assertRaises(Exception):
            endpoint.execute(self.root, {
                'project': 'pp', 'actor': 'mallory', 'action': 'bd',
                'args': ['update', created, '--add-label', '\nnewline', '--json']})
        self.assertEqual(labels_now(), before)
        self.assertEqual(self.reserved_labels(), [])


if __name__ == '__main__':
    unittest.main()
