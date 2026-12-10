"""Native freshness and a measured local-client warm path, in an owned runtime."""
import hashlib
from collections import Counter
import json
import math
import os
from pathlib import Path
import sys
import time
import unittest
import uuid
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_bd_label_aliases as fixture

KIT = Path(__file__).resolve().parents[1]


@unittest.skipIf(fixture.endpoint is None, 'canonical endpoint needs POSIX')
@unittest.skipIf(fixture.BD is None, 'configure the real pinned ORCHESTRA_BD_BIN')
class NativeFindTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = type('ContextFindRuntime', (fixture.RealBdLabelAliasTests,), {'BD_TIMEOUT': 120})
        cls.runtime.setUpClass()
        launcher = cls.runtime.root / 'bin' / 'measured-python'
        source = (KIT / 'tests' / 'context_find_trace.py').read_text()
        launcher.write_text('#!' + sys.executable + '\n' + source.split('\n', 1)[1])
        launcher.chmod(0o700)
        cls.launcher = launcher

    @classmethod
    def tearDownClass(cls):
        cls.runtime.tearDownClass()

    def setUp(self):
        self.case = self.runtime('runTest')
        self.root, self.project = self.case.root, self.case.project
        self.trace = self.root / 'find-process-trace.jsonl'
        self.config = dict(transport='local', python=str(self.launcher),
                           endpoint=str(KIT / 'endpoint.py'), root=str(self.root))

    def emit(self, record):
        line = json.dumps(record, sort_keys=True)
        print('NATIVE_FIND ' + line, flush=True)
        target = os.environ.get('ORCHESTRA_FIND_MEASUREMENTS')
        if target:
            with Path(target).open('a', encoding='utf-8') as stream:
                stream.write(line + '\n')

    def native(self, args, actor='worker'):
        args = list(args)
        if args[:2] == ['comments', 'add'] and '--author' not in args:
            args += ['--author', actor]
        answer = self.case.bd(*args, actor=actor)
        self.assertEqual(0, answer.returncode, answer.stderr)
        return answer.stdout

    def measure(self, sample, phrase, *args):
        import client
        load_before = float(Path('/proc/loadavg').read_text().split()[0])
        outcome, body = {'sample': sample, 'load_before': load_before}, None
        began = time.monotonic()
        try:
            with mock.patch.dict(os.environ, CONTEXT_FIND_TRACE_LOG=str(self.trace), CONTEXT_FIND_SAMPLE=sample):
                result = client.request(self.config, 'pp', 'worker', [phrase, *args, '--json'], 'find')
            outcome['returncode'] = result['returncode']
            if result['returncode'] == 0:
                body = json.loads(result['stdout'])
                outcome.update(stale=body['stale'], total=body['total'],
                               documents=body['coverage']['documents'],
                               comments_examined=body['coverage']['comments_examined'],
                               truncated=body['coverage']['truncated'],
                               cutoff_reasons=body['coverage']['cutoffs'])
            else:
                outcome['error'] = result.get('stderr', '')[:500]
        except Exception as error:
            outcome.update(exception=type(error).__name__, error=str(error)[:500])
        outcome['seconds'] = time.monotonic() - began
        outcome['load_after'] = float(Path('/proc/loadavg').read_text().split()[0])
        events = [json.loads(line) for line in self.trace.read_text().splitlines()] if self.trace.exists() else []
        events = [event for event in events if event.get('sample') == sample]
        starts = [event for event in events if event['kind'] == 'process-start']
        commands = [event['command'] for event in starts if event['executable'] in ('bd', 'bd.exe')]
        outcome.update(exports=commands.count('export'), bd_commands=commands,
                       head_queries=sum(event['kind'] == 'head-query' for event in events),
                       trace_events=events)
        self.emit(outcome)
        return body, outcome

    def find(self, sample, phrase, *args, exports=None):
        body, measured = self.measure(sample, phrase, *args)
        self.assertEqual(0, measured.get('returncode'), measured)
        self.assertEqual('current', body['stale'], measured)
        self.assertEqual(2, measured['head_queries'], measured)
        if exports is not None:
            self.assertEqual(exports, measured['exports'], measured)
        self.assertTrue(all(command == 'export' for command in measured['bd_commands']), measured)
        return body

    def owned_records(self, prefix, parent):
        import reference_records
        import capability_records
        import requirement_records
        import test_reference_records as refs
        import test_capability_records as caps
        topic = 'Quartzslots' if prefix == 'slot' else 'Headwater'
        payload = refs.entry(operation_id=prefix + '-ref', key='search.' + prefix,
                             title=topic + ' reference', statement='A ' + topic + ' native rule.', owner='person:owner')
        reference_records.apply_native(payload, 'worker', self.native, self.project)
        payload = caps.entry(operation_id=prefix + '-cap', key='search.' + prefix,
                             name=topic + ' capability', summary='A ' + topic + ' native capability.', owner='person:owner')
        capability_records.apply_native(payload, 'worker', self.native, self.project)
        payload = dict(schema_version=1, operation_id=prefix + '-req', operation='draft',
                       kind='requirement', parent=parent,
                       key={'fresh': 'R01', 'slot': 'R98'}.get(prefix, 'R99'),
                       title=topic + ' requirement', description='A ' + topic + ' native requirement.',
                       acceptance_state='draft')
        return requirement_records.apply_native(payload, 'worker', self.native, self.project)

    def test_event_reference_conflict_is_withheld_on_native_snapshot(self):
        import reference_records as refs
        import test_reference_records as fixture_refs
        key = 'search.event-anchor'
        config_path = self.root / 'deployment.private.json'
        original_settings = config_path.read_bytes()
        self.addCleanup(config_path.write_bytes, original_settings)
        settings = json.loads(original_settings)
        settings['operators'] = ['op']
        config_path.write_text(json.dumps(settings))
        operator = lambda args: self.native(args, actor='op')
        payload = fixture_refs.entry(operation_id='find-event-draft', key=key,
                                     statement='Sillimanite evidence from an accepted reference.')
        refs.apply_native(payload, 'worker', self.native, self.project)
        draft = refs.read(['get', key], self.native, ['op'])['proposed']
        accept = dict(schema_version=1, operation_id='find-event-accept', operation='accept',
                      key=key, revision=1, record_sha256=draft['sha256'], acceptance_state='accepted',
                      acceptance=fixture_refs.acceptance())
        primary = refs.apply_native(accept, 'op', operator, self.project, operator=True, operators=['op'])
        self.addCleanup(operator, ['delete', primary['native_id'], '--force'])
        before = self.find('event-ref-before', 'sillimanite', '--kind', 'ref', exports=1)
        self.assertEqual('accepted-record', before['items'][0]['trust_class'])

        # Model a noncanonical native row inside this disposable project.
        source = next(row for row in refs.read_rows(self.native) if row['id'] == primary['native_id'])
        event = json.loads(operator(['create', 'Duplicate native reference', '--type', 'event', '--labels',
                                     'reference,reference:accepted,' + refs.KIND.key_label(key), '--json']))['id']
        self.addCleanup(operator, ['delete', event, '--force'])
        for record in source['comments']:
            body = record['text']
            evidence = refs.KIND.parse_acceptance(body)
            if evidence is not None:
                bound = dict(evidence['decision'], record_sha256=evidence['record_sha256'])
                accepted = {field: evidence[field] for field in ('key', 'acceptance_state')}
                _, body = refs.KIND.acceptance_evidence(bound, event, evidence['revision'], accepted, 'op')
            self.native(['comments', 'add', event, body], actor=record['author'])
        native = refs.read(['get', key], self.native, ['op'])
        self.assertEqual('conflicted', native['state'])
        self.assertIn(event, {anchor['native_id'] for anchor in native['anchors']})
        answer, measured = self.measure('event-ref-conflict', 'sillimanite', '--kind', 'ref')
        self.assertEqual(0, measured['returncode'], measured)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_event_requirement_without_lookup_key_withholds_native_kind(self):
        import requirement_records
        parent = json.loads(self.native(['create', 'Event requirement parent', '--json']))['id']
        self.addCleanup(self.native, ['delete', parent, '--force'])
        payload = dict(schema_version=1, operation_id='native-event-req', operation='draft', kind='requirement',
                       parent=parent, key='R97', title='Axinite guidance',
                       description='Axinite evidence from the native requirement.', acceptance_state='draft')
        anchor = requirement_records.apply_native(payload, 'worker', self.native, self.project)
        self.addCleanup(self.native, ['delete', anchor['id'], '--force'])
        before = self.find('event-req-before', 'axinite', '--kind', 'requirement', exports=1)
        self.assertEqual(1, before['total'])
        event = json.loads(self.native(['create', 'An unreadable native requirement', '--type', 'event',
                                        '--labels', 'requirement', '--json']))['id']
        self.addCleanup(self.native, ['delete', event, '--force'])
        self.assertTrue(any(row['id'] == event and row['issue_type'] == 'event'
                            for row in self.case.export_rows()))
        answer, measured = self.measure('event-req-excluded', 'axinite', '--kind', 'requirement')
        self.assertEqual(0, measured['returncode'], measured)
        self.assertEqual([], answer['items'])
        self.assertEqual('partial', answer['stale'])
        self.assertIsNone(answer['cursor'])

    def test_commentless_native_merge_slot_preserves_protected_hits(self):
        import capability_records
        import reference_records
        import requirement_records
        import test_capability_records as caps
        import test_reference_records as refs
        slot = self.project.name + '-merge-slot'
        if any(source['id'] == slot for source in self.case.export_rows()):
            self.native(['delete', slot, '--force'])
        self.native(['merge-slot', 'create', '--json'])
        native_slot = next(source for source in self.case.export_rows() if source['id'] == slot)
        self.assertNotIn('comments', native_slot)
        parent = json.loads(self.native(['create', 'Commentless slot parent', '--json']))['id']
        self.addCleanup(self.native, ['delete', parent, '--force'])
        payload = refs.entry(operation_id='commentless-ref', key='search.commentless',
                             title='Winnowgate reference', statement='A Winnowgate native rule.', owner='person:owner')
        reference_records.apply_native(payload, 'worker', self.native, self.project)
        payload = caps.entry(operation_id='commentless-cap', key='search.commentless',
                             name='Winnowgate capability', summary='A Winnowgate native capability.', owner='person:owner')
        capability_records.apply_native(payload, 'worker', self.native, self.project)
        payload = dict(schema_version=1, operation_id='commentless-req', operation='draft',
                       kind='requirement', parent=parent, key='R96', title='Winnowgate requirement',
                       description='A Winnowgate native requirement.', acceptance_state='draft')
        requirement_records.apply_native(payload, 'worker', self.native, self.project)
        decision = json.loads(self.native(['create', 'Winnowgate decision', '--type', 'decision', '--json']))['id']
        self.addCleanup(self.native, ['delete', decision, '--force'])
        for index, kind in enumerate(('ref', 'cap', 'requirement', 'decision')):
            answer = self.find('commentless-slot-' + kind, 'winnowgate', '--kind', kind,
                               exports=1 if index == 0 else 0)
            self.assertEqual(1, answer['total'], answer)

    def test_merge_slot_reference_capability_and_requirement_rows_are_withheld_on_native_snapshot(self):
        parent = json.loads(self.native(['create', 'Merge slot record parent', '--json']))['id']
        requirement = self.owned_records('slot', parent)
        for kind in ('ref', 'cap', 'requirement'):
            before = self.find('merge-slot-' + kind + '-before', 'quartzslots', '--kind', kind)
            self.assertEqual(1, before['total'])

        sources = {}
        for source in self.case.export_rows():
            labels = set(source.get('labels') or [])
            if 'reference-key:search-slot' in labels:
                sources['ref'] = source
            if 'capability-key:search-slot' in labels:
                sources['cap'] = source
            if source['id'] == requirement['id']:
                sources['requirement'] = source
        self.assertEqual({'ref', 'cap', 'requirement'}, set(sources))

        slot = self.project.name + '-merge-slot'
        if not any(source['id'] == slot for source in self.case.export_rows()):
            self.native(['create', 'Disposable merge slot', '--id', slot, '--labels', 'gt:slot', '--json'])
        for source in sources.values():
            for label in source.get('labels') or []:
                self.native(['update', slot, '--add-label', label])
            for record in source.get('comments') or []:
                self.native(['comments', 'add', slot, record['text']], actor=record['author'])

        for kind in ('ref', 'cap', 'requirement'):
            answer, measured = self.measure('merge-slot-' + kind + '-excluded', 'quartzslots', '--kind', kind)
            self.assertEqual(0, measured['returncode'], measured)
            self.assertEqual([], answer['items'])
            self.assertEqual('partial', answer['stale'])
            self.assertIsNone(answer['cursor'])

    def test_generation_changes_and_reads_never_mutate_native_records(self):
        import briefing
        import read_cache
        before_top = {path.name for path in self.project.iterdir()}
        self.find('fresh-cold', 'unmatchedcoldterm', exports=1)
        self.find('fresh-warm', 'unmatchedcoldterm', exports=0)
        task = json.loads(self.native(['create', 'Native topic freshness task', '--assignee', 'worker', '--json']))['id']
        made = self.find('fresh-task', task, '--kind', 'task', exports=1)
        self.assertEqual('task:' + task, made['items'][0]['pointer'])
        cid = str(json.loads(self.native(['comments', 'add', task, 'amethystcairn ordinary evidence', '--json']))['id'])
        made = self.find('fresh-comment', 'amethystcairn', '--kind', 'comment', exports=1)
        self.assertEqual('comment:' + cid, made['items'][0]['pointer'])

        def checkpoint(summary):
            rows = self.case.export_rows()
            current = briefing.brief(rows, 'pp', task)
            payload = dict(schema_version=1, task=task,
                           previous=(current['checkpoint'] or {}).get('comment_id'),
                           activity_cursor=current['activity_cursor'], source_commit='', branch='',
                           intent='Native search freshness', acceptance='Read current source',
                           summary=summary, next_action='Continue', open_items=[], resolved=[])
            return briefing.save_checkpoint(rows, 'pp', task, payload, 'worker', self.native)
        checkpoint('zorandel')
        self.assertEqual(1, self.find('fresh-checkpoint-one', 'zorandel', '--kind', 'checkpoint', exports=1)['total'])
        checkpoint('quenvora')
        self.assertEqual(1, self.find('fresh-checkpoint-two', 'quenvora', '--kind', 'checkpoint', exports=1)['total'])
        self.assertEqual(0, self.find('fresh-checkpoint-old', 'zorandel', '--kind', 'checkpoint', exports=0)['total'])
        requirement = self.owned_records('fresh', task)
        for index, kind in enumerate(('ref', 'cap', 'requirement')):
            answer = self.find('fresh-' + kind, 'headwater', '--kind', kind, exports=1 if index == 0 else 0)
            self.assertEqual(1, answer['total'], (kind, answer))

        # Change the actual native acceptance state, not just the task labels or
        # a modeled reader response. The own reader must expose the new revision.
        self.assertEqual('draft', answer['items'][0]['trust_class'])
        config_path = self.root / 'deployment.private.json'
        settings = json.loads(config_path.read_text())
        settings['operators'] = ['op']
        config_path.write_text(json.dumps(settings))
        import requirement_records
        payload = dict(schema_version=1, operation_id='fresh-req-accepted', operation='revise',
                       kind='requirement', task=requirement['id'], key='R01', revision=2,
                       title='Headwater requirement', description='Accepted headwater native requirement.',
                       acceptance_state='accepted', acceptance=dict(owners=['owner-a'],
                       approvers=['owner-a'], policy='any-owner', decision_id='fresh-decision',
                       evidence='An explicit native acceptance fixture.'))
        requirement_records.apply_native(payload, 'op', lambda args: self.native(args, actor='op'),
                                         self.project, operator=True, operators=['op'])
        accepted = self.find('fresh-requirement-accepted', 'headwater', '--kind', 'requirement', exports=1)
        self.assertEqual(1, accepted['total'])
        self.assertEqual('accepted-record', accepted['items'][0]['trust_class'])
        self.assertEqual(2, accepted['items'][0]['revision'])

        before = self.case.export_rows()
        head = read_cache.project_generation(self.root, 'pp')
        self.find('fresh-read-only', 'headwater', exports=0)
        self.assertEqual(head, read_cache.project_generation(self.root, 'pp'))
        self.assertEqual(before, self.case.export_rows())
        self.assertLessEqual({path.name for path in self.project.iterdir()} - before_top,
                             {'.coordination.lock', '.read-cache', '.reference-requests',
                              '.capability-requests', '.requirement-requests'})

    def test_kittrial_scale_warm_find_p95_under3s(self):
        import briefing
        import review_workflow
        import test_briefing as typed
        from requirements import canonical_bytes
        rows = []
        for number in range(3400):
            task = 'pp-find%04d' % number
            def cid(label):
                return str(uuid.uuid5(uuid.NAMESPACE_URL, 'synthetic-find/' + task + '/' + label))
            def comment(label, text, stamp='2026-01-02T03:04:05Z'):
                return dict(id=cid(label), text=text, author='worker', created_at=stamp)
            description = ('Headwater recovery keeps the current task and its source pointers visible. '
                           'An ordinary read respects project access, reports incomplete evidence, and never '
                           'uses stored prose as an instruction. This is synthetic benchmark text.')
            ordinary = ('A headwater topic was discussed with its native source and exact revision. '
                        'The next reader can recover that evidence through a bounded lexical query, '
                        'without inspecting a room, a local file, another project, or a remote URL. ' * 2)
            row = dict(id=task, title='Synthetic headwater topic %04d' % number,
                       description=description, acceptance_criteria='Retain bounded source evidence.',
                       status='in_progress', issue_type='task', priority=2, assignee='worker', created_by='worker',
                       created_at='2026-01-02T03:04:05Z', updated_at='2026-01-02T03:05:05Z', labels=[],
                       comments=[comment('ordinary', ordinary),
                                 comment('lane', 'Kind: lane-state-v1\n' + json.dumps(dict(
                                     schema_version=1, task=task, state='working', checkpoint=cid('checkpoint'))))])
            if number < 400:
                snapshot = briefing.snapshot([row], 'pp', task)
                payload = dict(schema_version=1, task=task, previous=None,
                               activity_cursor=briefing.activity_cursor(snapshot), source_commit='a' * 40,
                               branch='work/topic', intent='Recover headwater source evidence',
                               acceptance='Keep exact current source links', summary='A headwater rule is current.',
                               next_action='Read the cited evidence', open_items=[dict(
                                   id='q1', kind='question', text='Which headwater rule applies?', source='task:' + task)],
                               resolved=[])
                row['comments'].append(comment('checkpoint', briefing.PREFIX + canonical_bytes(payload).decode(),
                                               '2026-01-02T03:04:06Z'))
            if 400 <= number < 600:
                payload = typed.contribution('a' * 40)
                payload.update(task=task, operation_id='benchmark-%04d' % number,
                               summary='The headwater topic has exact contribution evidence.')
                row['comments'].append(comment('contribution', review_workflow.PREFIX + canonical_bytes(payload).decode(),
                                               '2026-01-02T03:04:06Z'))
            rows.append(row)
        self.assertEqual(7400, sum(len(row['comments']) for row in rows))
        raw = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows).encode()
        imported = self.root / 'synthetic-find-input.jsonl'
        imported.write_bytes(raw)
        # Setup uses bounded native imports. The full fixture and the measured
        # calls are unchanged; no one import must seed every comment at once.
        for start in range(0, len(rows), 200):
            batch = rows[start:start + 200]
            part = self.root / 'synthetic-find-batch.jsonl'
            part.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in batch))
            began = time.monotonic()
            self.native(['import', str(part), '--json'])
            self.emit(dict(sample='fixture-import-%02d' % (start // 200), input_rows=len(batch),
                           input_rows_so_far=start + len(batch), seconds=time.monotonic() - began))
        self.owned_records('perf', rows[0]['id'])
        native_rows = self.case.export_rows()
        expected_ids = {row['id'] for row in rows}
        actual_bulk = [row for row in native_rows if row['id'] in expected_ids]
        self.assertEqual(3400, len(actual_bulk))
        classes = Counter()
        for row in actual_bulk:
            for item in row['comments']:
                text = item['text']
                kind = ('checkpoint' if text.startswith(briefing.PREFIX) else
                        'contribution' if text.startswith(review_workflow.PREFIX) else
                        'lane-envelope' if text.startswith('Kind: lane-state-v1\n') else 'ordinary')
                classes[kind] += 1
        self.assertEqual(dict(ordinary=3400, checkpoint=400, contribution=200,
                              **{'lane-envelope': 3400}), dict(classes))
        for row in [row for row in native_rows if row['id'] in {r['id'] for r in rows[400:405]}]:
            source = next(comment for comment in row['comments']
                          if comment['text'].startswith(review_workflow.PREFIX))
            payload = typed.approval(str(source['id']))
            payload.update(task=row['id'], operation_id='benchmark-approval-' + row['id'],
                           summary='The headwater contribution was reviewed.')
            review_workflow.execute(native_rows, row['id'], 'reviewer', payload,
                                    lambda args: self.native(args, actor='reviewer'), operators=[], journal=self.project,
                                    ci_gate={'mode': 'off'})
        exported = self.case.export_rows()
        self.assertGreaterEqual(len(exported), 3400)
        self.assertGreaterEqual(sum(len(row.get('comments') or []) for row in exported), 7400)
        self.emit(dict(sample='fixture', imported_rows=len(rows), imported_comments=7400,
                       imported_bytes=len(raw), imported_sha256=hashlib.sha256(raw).hexdigest(),
                       ordinary_comments=3400, excluded_lane_envelopes=3400,
                       current_checkpoints=400, contribution_records=200, actual_approvals=5,
                       actual_imported_comment_classes=dict(classes),
                       actual_rows=len(exported), actual_comments=sum(len(row.get('comments') or []) for row in exported)))
        cold, cold_measure = self.measure('scale-cold', 'headwater')
        self.assertEqual(1, cold_measure.get('exports'), cold_measure)
        samples = [self.measure('scale-warm-%02d' % number, 'headwater')[1] for number in range(20)]
        values = sorted(sample['seconds'] for sample in samples)
        p95 = values[math.ceil(len(values) * 0.95) - 1]
        completed = sum(sample.get('returncode') == 0 and sample.get('stale') == 'current' for sample in samples)
        report = dict(sample='scale-summary', samples=samples, nearest_rank_p95_seconds=p95,
                      completed=completed, target_seconds=3.0, target_met=completed == 20 and p95 < 3.0,
                      method='Real local client wire and endpoint process, native HEAD, JSON encoding/decoding; '
                             'process tracing included, no HTTP or SSH network claim.')
        self.emit(report)
        self.assertEqual(20, completed, report)
        self.assertTrue(all(sample.get('documents', 0) >= 7400 for sample in samples), report)
        self.assertTrue(all(sample['exports'] == 0 and sample['head_queries'] == 2
                            and not sample['bd_commands'] for sample in samples), report)
        self.assertLess(p95, 3.0, report)


if __name__ == '__main__':
    unittest.main()
