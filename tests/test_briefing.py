"""Worker handoff invariants and lossless, snapshot-bound history reads."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import briefing as b
import client
import review_workflow as w
from requirements import canonical_bytes
from lifecycle import DIMENSIONS
from test_lifecycle import NativeStore, payload, scope

TASK = 'trial-task'
PROJECT = 'trial'
STAMP = '2026-09-15T10:00:00Z'


def contribution(commit):
    return dict(schema_version=1, operation='contribute', operation_id='send-1', task=TASK,
                previous=None, repository='ssh://git/example', commit=commit,
                base_commit='b' * 40,
                delivery=dict(kind='bundle', path='server:/rev.bundle', sha256='c' * 64),
                summary='Contribution delivered', supersedes=None)


def approval(contribution_id):
    return dict(schema_version=1, operation='approve', operation_id='approve-1', task=TASK,
                previous=contribution_id, contribution=contribution_id, summary='Reviewed')


def add_review(data, p, cid, author='alice/session'):
    data[0].setdefault('comments', []).append(
        dict(id=cid, author=author, created_at=STAMP,
             text=w.PREFIX + canonical_bytes(p).decode()))


def comment(cid, text='A finding', stamp=STAMP, author='alice/session'):
    return dict(id=str(cid), text=text, author=author, created_at=stamp)


def rows():
    return [dict(id=TASK, title='A task', issue_type='task', status='in_progress',
                 assignee='alice/session', description='Intent', acceptance_criteria='Acceptance',
                 labels=[], comments=[comment('first')])]


def checkpoint(data, **changes):
    current, _ = b.checkpoints(data[0])
    snap = b.snapshot(data, PROJECT, TASK)
    result = dict(schema_version=1, task=TASK,
                  previous=str(current[1]['id']) if current else None,
                  activity_cursor=b.activity_cursor(snap),
                  source_commit='abc123', branch='work/feature', intent='Deliver the feature',
                  acceptance='Pass the agreed checks', summary='Implementation is underway',
                  next_action='Run the focused tests', open_items=[], resolved=[])
    result.update(changes)
    return result


def append_checkpoint(data, cid, p):
    data[0]['comments'].append(comment(cid, b.PREFIX + canonical_bytes(p).decode()))


def save_cp(data, cid, **changes):
    """Save a checkpoint through save_checkpoint (server-computed provenance) and
    append the stored comment. Returns the stored payload."""
    writes = []
    def run(args):
        writes.append(args)
        return json.dumps(dict(id=cid))
    p = checkpoint(data, **changes)
    b.save_checkpoint(data, PROJECT, TASK, p, 'alice/session', run, provenance_writes=True)
    # The stored comment is what save_checkpoint wrote (with server provenance).
    stored_text = writes[0][3]
    data[0]['comments'].append(comment(cid, stored_text))
    return json.loads(stored_text[len(b.PREFIX):])


def blocker():
    return dict(id='blocker-1', kind='blocker', text='Waiting for schema decision', source='trial-task-cfirst')


class CheckpointTests(unittest.TestCase):
    def test_legacy_unknown_is_not_assertion_of_no_unresolved_work(self):
        data = rows()
        result = b.brief(data, PROJECT, TASK)
        self.assertIsNone(result['unresolved']['total'])
        self.assertIsNone(result['checkpoint'])
        self.assertIn('UNKNOWN', b.format_brief(result))
        append_checkpoint(data, 'cp1', checkpoint(data))
        self.assertEqual(b.brief(data, PROJECT, TASK)['unresolved']['total'], 0)

    def test_provenance_and_new_edited_deleted_activity(self):
        data = rows()
        p = checkpoint(data)
        append_checkpoint(data, 'cp1', p)
        result = b.brief(data, PROJECT, TASK)
        cp = result['checkpoint']
        self.assertEqual(cp['author']['text'], 'alice/session')
        self.assertEqual(cp['timestamp'], STAMP)
        self.assertEqual(cp['source_commit'], 'abc123')
        self.assertEqual(cp['incorporated_activity_cursor'], p['activity_cursor'])
        self.assertFalse(cp['newer_activity'])
        mutations = [lambda d: d[0]['comments'].append(comment('late', stamp='2026-09-14T00:00:00Z')),
                     lambda d: d[0]['comments'][0].update(text='Edited finding'),
                     lambda d: d[0]['comments'].pop(0),
                     lambda d: d[0].update(assignee='bob/session')]
        for mutate in mutations:
            revised = copy.deepcopy(data)
            mutate(revised)
            self.assertTrue(b.brief(revised, PROJECT, TASK)['checkpoint']['newer_activity'])

    def test_checkpoint_save_checks_both_previous_and_incorporated_activity(self):
        data = rows()
        p = checkpoint(data)
        append_checkpoint(data, 'cp1', p)
        next_p = checkpoint(data)
        stale = dict(next_p, previous=None)
        with self.assertRaisesRegex(ValueError, 'Stale previous'):
            b.save_checkpoint(data, PROJECT, TASK, stale, 'alice/session', lambda _: self.fail('write'), provenance_writes=True)
        data[0]['comments'].append(comment('new'))
        with self.assertRaisesRegex(ValueError, 'Activity changed'):
            b.save_checkpoint(data, PROJECT, TASK, next_p, 'alice/session', lambda _: self.fail('write'), provenance_writes=True)

    def test_lost_response_reconciles_exact_checkpoint_without_second_write(self):
        data = rows()
        p = checkpoint(data)
        append_checkpoint(data, 'cp1', p)
        data[0]['comments'].append(comment('new'))
        result = b.save_checkpoint(data, PROJECT, TASK, p, 'alice/session', lambda _: self.fail('duplicate write'), provenance_writes=True)
        self.assertEqual(result['comment_id'], 'cp1')
        self.assertTrue(result['reconciled'])
        self.assertGreater(result['bytes'], 0)

    def test_concurrent_checkpoint_branches_fail_instead_of_arbitrary_winner(self):
        data = rows()
        p = checkpoint(data)
        append_checkpoint(data, 'cp1', p)
        append_checkpoint(data, 'cp2', dict(p, summary='Competing summary'))
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            b.brief(data, PROJECT, TASK)

    def test_old_items_survive_recent_prose_until_explicit_resolution(self):
        data = rows()
        first = checkpoint(data, open_items=[blocker()])
        append_checkpoint(data, 'cp1', first)
        data[0]['comments'].extend(comment(str(n), 'Everything is now resolved!') for n in range(30))
        second = checkpoint(data, open_items=[blocker()])
        append_checkpoint(data, 'cp2', second)
        self.assertEqual(b.brief(data, PROJECT, TASK)['unresolved']['items'], [blocker()])
        dropped = checkpoint(data)
        with self.assertRaisesRegex(ValueError, 'Carry every unresolved'):
            b.save_checkpoint(data, PROJECT, TASK, dropped, 'alice/session', lambda _: self.fail('write'), provenance_writes=True)
        resolved = dict(dropped, resolved=[dict(id='blocker-1', reason='Superseded by accepted schema', evidence='decision-2')])
        append_checkpoint(data, 'cp3', resolved)
        self.assertEqual(b.brief(data, PROJECT, TASK)['unresolved']['total'], 0)
        history = b.snapshot(data, PROJECT, TASK)['entries']
        self.assertTrue(any('decision-2' in e['body'] for e in history))
        self.assertTrue(any('Waiting for schema decision' in e['body'] for e in history))

    def test_open_item_cannot_be_replaced_in_place_to_evade_resolution(self):
        first = checkpoint(rows(), open_items=[blocker()])
        replacement = dict(blocker(), kind='question', text='Unrelated question', source='different-source')
        with self.assertRaises(ValueError):
            b.transition(first, dict(first, open_items=[replacement]))

    def test_resolution_requires_evidence(self):
        p = checkpoint(rows(), resolved=[dict(id='blocker-1', reason='Resolved', evidence='')])
        with self.assertRaises(ValueError):
            b.validate_checkpoint(p, TASK)

    def test_dependencies_are_named_in_one_order_whatever_the_row_holds(self):
        """A-SL2-02: the order of a row's dependencies is not promised; the first eight are picked after sorting."""
        edges = [dict(type='blocks', depends_on_id='trial-up%d' % n) for n in range(8)]
        edges += [dict(type=kind, depends_on_id='trial-up3') for kind in ('tracks', 'related')]
        self.assertEqual(len(edges), 10)
        parent = dict(type='parent-child', depends_on_id='trial-epic')
        answers = []
        for order in (edges, edges[::-1], edges[5:] + [parent] + edges[:5]):
            data = rows()
            data[0]['dependencies'] = [dict(edge) for edge in order]
            result = b.brief(data, PROJECT, TASK)
            answers.append((json.dumps(result, ensure_ascii=False), b.format_brief(result)))
            self.assertEqual((10, 2), (result['dependencies']['total'], result['dependencies']['omitted']))
            self.assertEqual([(d['depends_on_id']['text'], d['type']['text']) for d in result['dependencies']['items']],
                             [('trial-up0', 'blocks'), ('trial-up1', 'blocks'), ('trial-up2', 'blocks'),
                              ('trial-up3', 'blocks'), ('trial-up3', 'related'), ('trial-up3', 'tracks'),
                              ('trial-up4', 'blocks'), ('trial-up5', 'blocks')])
        self.assertEqual(answers[0], answers[1])

    def test_native_dependencies_and_six_completion_facts_are_separate(self):
        store = NativeStore().seed()
        store.record(payload('tested', 'failed', operation='test-failed'))
        store.rows[0]['status'] = 'closed'
        store.rows[0]['dependencies'] = [dict(type='blocks', depends_on_id='trial-upstream')]
        result = b.brief(store.rows, PROJECT, TASK)
        self.assertEqual(set(result['lifecycle']), set(DIMENSIONS))
        self.assertEqual(result['lifecycle']['implemented']['value'], 'passed')
        self.assertEqual(result['lifecycle']['tested']['value'], 'failed')
        for dim in ('reviewed', 'integrated', 'deployed', 'live-verified'):
            self.assertEqual(result['lifecycle'][dim]['value'], 'unknown')
        self.assertEqual(result['dependencies']['items'][0]['depends_on_id']['text'], 'trial-upstream')


class NewerActivityTests(unittest.TestCase):
    """kittrial-5bb.1: a stale checkpoint must not hide newer directions."""

    def directed_rows(self, directions=3):
        """Analysis task, no contribution, an old no-action checkpoint, then
        `directions` later coordinator comments plus one later own comment.
        The checkpoint is saved through save_checkpoint so it carries the
        server-computed provenance (digests) of the activity it incorporates."""
        data = rows()
        data[0]['description'] = 'Analyze the options; no code contribution is expected.'
        save_cp(data, 'cp1', summary='Analysis complete; nothing is pending',
                next_action='No work outstanding; wait quietly')
        for n in range(directions):
            data[0]['comments'].append(comment(f'dir{n}', f'Coordinator direction {n}',
                                               f'2026-09-16T0{n}:00:00Z', author='coordinator/session'))
        data[0]['comments'].append(comment('own', 'Own working note', '2026-09-16T09:00:00Z'))
        return data

    def test_outstanding_directions_surface_with_entry_ids_and_qualified_next_action(self):
        data = self.directed_rows(3)
        result = b.brief(data, PROJECT, TASK)
        self.assertTrue(result['checkpoint']['newer_activity'])
        newer = result['newer']
        self.assertIsNotNone(newer)
        self.assertEqual(newer['other_count'], 3)
        self.assertEqual(newer['own_count'], 1)
        self.assertEqual([a['text'] for a in newer['other_authors']['items']], ['coordinator/session'])
        self.assertEqual(newer['other_authors']['omitted'], 0)
        self.assertEqual(newer['coverage'], 'snapshot')
        surfaced = {e['entry_id'] for e in newer['entries']}
        self.assertTrue({f'{TASK}-cdir{n}' for n in range(3)} <= surfaced)
        self.assertEqual(newer['history'], 'history ' + TASK)
        self.assertIn('--since ', newer['history_new'])
        self.assertTrue(all(e['author']['text'] for e in newer['entries']))
        self.assertIn('STALE CHECKPOINT', result['next_action'])
        self.assertIn('No work outstanding; wait quietly', result['next_action'])
        self.assertNotEqual(result['next_action'], 'No work outstanding; wait quietly')

    def test_reading_clears_nothing_and_checkpoint_stays_authoritative(self):
        data = self.directed_rows()
        before = b.activity_cursor(b.snapshot(data, PROJECT, TASK))
        first = b.brief(data, PROJECT, TASK)
        second = b.brief(data, PROJECT, TASK)
        self.assertEqual(b.activity_cursor(b.snapshot(data, PROJECT, TASK)), before)
        self.assertEqual(first['newer'], second['newer'])
        self.assertEqual(first['newer']['other_count'], 3)
        # A checkpoint retry against the same activity still reconciles instead of writing.
        replay = json.loads(data[0]['comments'][1]['text'][len(b.PREFIX):])
        replay.pop('direction_owner',None)
        retried = b.save_checkpoint(data, PROJECT, TASK, replay, 'alice/session',
                                    lambda _: self.fail('duplicate write'), provenance_writes=True)
        self.assertEqual(retried['comment_id'], 'cp1')
        self.assertTrue(retried['reconciled'])

    def test_bounded_output_still_identifies_every_unincorporated_entry(self):
        data = self.directed_rows(3)
        for n in range(9):
            data[0]['comments'].append(comment(f'extra{n}', f'More direction {n}',
                                               '2026-09-17T00:00:00Z', author='coordinator/session'))
        data[0]['comments'].append(comment('late', 'Late backdated note', '2026-09-14T00:00:00Z',
                                           author='coordinator/session'))
        data[0]['comments'][0]['text'] = 'Edited original finding'
        result = b.brief(data, PROJECT, TASK)
        newer = result['newer']
        # Per-entry digests identify the late backdated note AND the edited
        # comment exactly, even though both predate/retain old timestamps.
        self.assertEqual(newer['other_count'], 13)
        self.assertEqual(newer['own_count'], 2)
        self.assertEqual(newer['fresh_count'], 14)
        self.assertEqual(newer['changed_or_late_count'], 1)
        self.assertEqual(len(newer['entries']), b.NEWER_MAX)
        self.assertEqual(newer['omitted'], 15 - b.NEWER_MAX)
        # Fresh entries fill the bounded excerpt first; the edited pre-checkpoint
        # comment is still counted exactly via its changed content digest.
        changed = [e for e in newer['entries'] if e['changed']]
        self.assertEqual(changed, [])
        # Direct summary with few fresh entries surfaces the changed one with its flag.
        small = self.directed_rows(1)
        small[0]['comments'][0]['text'] = 'Edited original finding'
        newer_small = b.brief(small, PROJECT, TASK)['newer']
        flagged = [e['entry_id'] for e in newer_small['entries'] if e['changed']]
        self.assertEqual(flagged, [f'{TASK}-cfirst'])
        self.assertEqual(newer_small['changed_or_late_count'], 1)

    def test_legacy_checkpoint_without_digests_reports_timestamp_coverage(self):
        data = rows()
        legacy = dict(schema_version=1, task=TASK, previous=None,
                      activity_cursor=b.activity_cursor(b.snapshot(data, PROJECT, TASK)),
                      source_commit='abc123', branch='work/feature', intent='Deliver the feature',
                      acceptance='Pass the agreed checks', summary='Implementation is underway',
                      next_action='Run the focused tests', open_items=[], resolved=[])
        data[0]['comments'].append(comment('cp1', b.PREFIX + canonical_bytes(legacy).decode(),
                                           '2026-09-15T12:00:00Z'))
        data[0]['comments'].append(comment('dir0', 'Coordinator direction 0',
                                           '2026-09-16T00:00:00Z', author='coordinator/session'))
        # Sanity: the stored cursor covered only the original comment, so dir0 diverges.
        self.assertNotEqual(legacy['activity_cursor'],
                            b.activity_cursor(b.snapshot(data, PROJECT, TASK, 'cp1')))
        result = b.brief(data, PROJECT, TASK)
        newer = result['newer']
        self.assertIsNotNone(newer)
        self.assertEqual(newer['coverage'], 'timestamp')
        self.assertIn('TIMESTAMP', result['next_action'])
        self.assertIn('TIMESTAMP', newer['note'])

    def test_no_checkpoint_and_current_checkpoint_have_no_newer_summary(self):
        self.assertIsNone(b.brief(rows(), PROJECT, TASK)['newer'])
        data = rows()
        append_checkpoint(data, 'cp1', checkpoint(data))
        result = b.brief(data, PROJECT, TASK)
        self.assertIsNone(result['newer'])
        self.assertNotIn('STALE CHECKPOINT', result['next_action'])
        text = b.format_brief(b.brief(self.directed_rows(), PROJECT, TASK))
        self.assertIn('coordinator/session', text)
        self.assertIn('history ' + TASK, text)
        # An unchanged checkpoint must NOT print the no-checkpoint line.
        quiet = b.format_brief(b.brief(data, PROJECT, TASK))
        self.assertIn('Checkpoint: cp1', quiet)
        self.assertNotIn('No checkpoint yet', quiet)

    def test_newer_summary_tracks_the_current_checkpoint_of_a_chain(self):
        data = rows()
        save_cp(data, 'cp1')
        data[0]['comments'].append(comment('mid', 'Middle direction', '2026-09-16T00:00:00Z',
                                           author='coordinator/session'))
        save_cp(data, 'cp2')
        data[0]['comments'].append(comment('after', 'Direction after cp2', '2026-09-18T00:00:00Z',
                                           author='coordinator/session'))
        newer = b.brief(data, PROJECT, TASK)['newer']
        self.assertIsNotNone(newer)
        entry_ids = {e['entry_id'] for e in newer['entries']}
        self.assertIn(f'{TASK}-cafter', entry_ids)
        self.assertNotIn(f'{TASK}-ccp1', entry_ids)
        self.assertNotIn(f'{TASK}-ccp2', entry_ids)
        self.assertNotIn(f'{TASK}-cmid', entry_ids)
        self.assertEqual(newer['other_count'], 1)


class ReviewV3Tests(unittest.TestCase):
    """kittrial-5bb.1 review 01a0bc6c: digest-binding, ack-not-resolution, compatibility-cap."""

    def writes(self):
        calls = []
        return calls, lambda args: (calls.append(args), json.dumps(dict(id='cpX')))[1]

    def test_fabricated_digests_are_rejected_and_correct_map_accepted(self):
        data = rows()
        snap = b.snapshot(data, PROJECT, TASK)
        real = dict(snap['entry_digests'])
        p = checkpoint(data)
        bads = [{'fabricated': '0' * 64}, {**real, 'extra': '1' * 64}]
        if real:
            first = next(iter(real))
            bads.append({**real, first: '0' * 64})
        for bad in bads:
            calls, run = self.writes()
            with self.subTest(bad=sorted(bad)), self.assertRaisesRegex(ValueError, 'does not match'):
                b.save_checkpoint(data, PROJECT, TASK, dict(p, incorporated_digests=bad), 'alice/session', run, provenance_writes=True)
            self.assertEqual(calls, [])
        calls, run = self.writes()
        result = b.save_checkpoint(data, PROJECT, TASK, dict(p, incorporated_digests=real), 'alice/session', run, provenance_writes=True)
        self.assertFalse(result['reconciled'])
        self.assertEqual(len(calls), 1)
        stored = json.loads(calls[0][3][len(b.PREFIX):])
        self.assertEqual(stored['provenance']['digests'], real)
        self.assertNotIn('incorporated_digests', stored)

    def test_omitted_digests_are_computed_server_side(self):
        data = rows()
        calls, run = self.writes()
        b.save_checkpoint(data, PROJECT, TASK, checkpoint(data), 'alice/session', run, provenance_writes=True)
        stored = json.loads(calls[0][3][len(b.PREFIX):])
        self.assertEqual(stored['provenance']['covered'], 1)
        self.assertEqual(set(stored['provenance']['digests']), {f'{TASK}-cfirst'})

    def test_provenance_endpoint_supplies_cursor_and_map(self):
        data = rows()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            out = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                       [TASK, '--provenance'], {}, run))
            self.assertEqual(out['activity_cursor'], b.activity_cursor(b.snapshot(data, PROJECT, TASK)))
            self.assertEqual(set(out['provenance']['digests']), {f'{TASK}-cfirst'})
            self.assertEqual(out['provenance']['covered'], 1)
            p = checkpoint(data, provenance=out['provenance'])
            p['activity_cursor'] = out['activity_cursor']
            calls, run2 = self.writes()
            b.save_checkpoint(data, PROJECT, TASK, p, 'alice/session', run2, provenance_writes=True)
            self.assertEqual(len(calls), 1)
            data[0]['comments'].append(comment('cp1', calls[0][3]))
            # The served verification path classifies the snapshot exactly.
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertEqual(verified['coverage'], 'verified')
            self.assertEqual(verified['unchanged'], 1)


    def test_acknowledgement_is_not_resolution_and_edits_invalidate_it(self):
        data = rows()
        save_cp(data, 'cp0')
        data[0]['comments'].append(comment('dir0', 'Coordinator direction', '2026-09-16T00:00:00Z',
                                           author='coordinator/session'))
        # A checkpoint that incorporates the direction via digests only still leaves it outstanding.
        newer = b.brief(data, PROJECT, TASK)['newer']
        self.assertEqual(newer['unresolved_directions']['total'], 1)
        self.assertEqual(newer['unresolved_directions']['items'][0]['state'], 'unacknowledged')
        digest = b.snapshot(data, PROJECT, TASK)['entry_digests'][f'{TASK}-cdir0']
        save_cp(data, 'cp1', directions=[dict(id=f'{TASK}-cdir0', state='acknowledged', digest=digest)])
        after = b.brief(data, PROJECT, TASK)
        self.assertIsNone(after['newer'])
        self.assertEqual(after['directions']['total'], 1)
        self.assertEqual(after['directions']['items'][0]['state'], 'acknowledged')
        # Editing the direction invalidates the earlier acknowledgement.
        dir_comment = next(cm for cm in data[0]['comments'] if cm['id'] == 'dir0')
        dir_comment['text'] = 'Edited coordinator direction'
        revised = b.brief(data, PROJECT, TASK)
        self.assertTrue(revised['checkpoint']['newer_activity'])
        self.assertIn('outstanding direction', revised['next_action'])
        self.assertEqual(revised['newer']['unresolved_directions']['items'][0]['state'], 'acknowledged')
        # Only an explicit resolved/superseded disposition with matching digest clears it.
        edited = b.snapshot(data, PROJECT, TASK)['entry_digests'][f'{TASK}-cdir0']
        save_cp(data, 'cp2', directions=[dict(id=f'{TASK}-cdir0', state='resolved', digest=edited,
                                              note='Direction implemented', evidence='commit abc123')])
        self.assertEqual(b.brief(data, PROJECT, TASK)['directions']['total'], 0)
        # A resolution against a stale digest is rejected before any write.
        dir_comment['text'] = 'Re-edited coordinator direction'
        calls, run = self.writes()
        stale = checkpoint(data, directions=[dict(id=f'{TASK}-cdir0', state='resolved', digest=edited,
                                                  note='x', evidence='y')])
        with self.assertRaisesRegex(ValueError, 'does not match the incorporated entry'):
            b.save_checkpoint(data, PROJECT, TASK, stale, 'alice/session', run, provenance_writes=True)
        self.assertEqual(calls, [])

    def test_wrong_state_or_missing_evidence_rejected(self):
        data = rows()
        digest = b.snapshot(data, PROJECT, TASK)['entry_digests'][f'{TASK}-cfirst']
        for dirs in ([dict(id=f'{TASK}-cfirst', state='done', digest=digest)],
                     [dict(id=f'{TASK}-cfirst', state='resolved', digest=digest)],
                     [dict(id=f'{TASK}-cfirst', state='acknowledged', digest='bad')]):
            with self.subTest(dirs=dirs), self.assertRaises(ValueError):
                b.validate_checkpoint(checkpoint(data, directions=dirs), TASK)

    def test_large_history_stays_bounded_and_template_roundtrips(self):
        data = rows()
        for n in range(250):
            data[0]['comments'].append(comment(f'c{n}', f'Comment {n}', '2026-09-17T00:00:00Z'))
        calls, run = self.writes()
        b.save_checkpoint(data, PROJECT, TASK, checkpoint(data), 'alice/session', run, provenance_writes=True)
        stored_text = calls[0][3]
        stored = json.loads(stored_text[len(b.PREFIX):])
        self.assertLessEqual(len(stored['provenance']['digests']), b.DIGEST_WINDOW)
        self.assertEqual(stored['provenance']['covered'], 251)
        self.assertNotEqual(stored['provenance']['chain'], b.ZERO_HASH)
        self.assertLessEqual(len(stored_text.encode('utf-8')), 80 * 1024)
        # Served template roundtrip: the shipped template parses into a valid write.
        template = json.loads((Path(__file__).resolve().parents[1] / 'templates' / 'CHECKPOINT.json').read_text(encoding='utf-8'))
        payload = checkpoint(data, **{k: v for k, v in template.items() if k in
                                      ('source_commit', 'branch', 'intent', 'acceptance', 'summary', 'next_action')})
        b.validate_checkpoint(payload, TASK)
        # Legacy payload (pre-digest fields only) still validates for read/retry paths.
        b.validate_checkpoint(payload, TASK, require_digests=False)
        self.assertNotIn('incorporated_digests', payload)
        self.assertNotIn('provenance', payload)


class ReviewV4Tests(unittest.TestCase):
    """kittrial-5bb.1 review 01a0c65a: exact retry, provenance roundtrip, bounded coverage,
    direction continuity, final-record cap."""

    def writes(self):
        calls = []
        return calls, lambda args: (calls.append(args), json.dumps(dict(id='cpN')))[1]

    def many(self, count=251):
        data = rows()
        for n in range(count - 1):
            data[0]['comments'].append(comment(f'c{n}', f'Comment {n}', '2026-09-17T00:00:00Z'))
        return data

    def store(self, data, cid, **changes):
        """Save through save_checkpoint, append the stored comment, return payload."""
        calls, run = self.writes()
        b.save_checkpoint(data, PROJECT, TASK, checkpoint(data, **changes), 'alice/session', run, provenance_writes=True)
        data[0]['comments'].append(comment(cid, calls[0][3]))
        return json.loads(calls[0][3][len(b.PREFIX):])

    def test_exact_original_request_retry_reconciles_without_second_write(self):
        data = rows()
        p = checkpoint(data)
        calls, run = self.writes()
        first = b.save_checkpoint(data, PROJECT, TASK, dict(p), 'alice/session', run, provenance_writes=True)
        self.assertFalse(first['reconciled'])
        data[0]['comments'].append(comment('cp1', calls[0][3]))
        # Identical retry of the ORIGINAL request (no provenance fields at all).
        again, run2 = self.writes()
        retry = b.save_checkpoint(data, PROJECT, TASK, dict(p), 'alice/session', run2, provenance_writes=True)
        self.assertTrue(retry['reconciled'])
        self.assertEqual(retry['comment_id'], 'cp1')
        self.assertEqual(again, [])
        # A legacy payload stored without provenance also reconciles exactly.
        legacy = rows()
        lp = checkpoint(legacy)
        append_checkpoint(legacy, 'cpL', lp)
        retried = b.save_checkpoint(legacy, PROJECT, TASK, dict(lp), 'alice/session', lambda _: self.fail('write'), provenance_writes=True)
        self.assertTrue(retried['reconciled'])


    def test_provenance_roundtrip_at_and_beyond_the_window_boundary(self):
        data = self.many(251)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            out = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                       [TASK, '--provenance'], {}, run))
            self.assertEqual(out['provenance']['covered'], 251)
            self.assertLessEqual(len(out['provenance']['digests']), b.DIGEST_WINDOW)
            p = checkpoint(data, provenance=out['provenance'])
            p['activity_cursor'] = out['activity_cursor']
            calls, run2 = self.writes()
            result = b.save_checkpoint(data, PROJECT, TASK, p, 'alice/session', run2, provenance_writes=True)
            self.assertEqual(result['covered'], 251)
            self.assertEqual(len(calls), 1)
            # A fabricated map is still rejected at and beyond the boundary.
            bad = dict(p, provenance=dict(out['provenance'], covered=999))
            with self.assertRaisesRegex(ValueError, 'does not match'):
                b.save_checkpoint(data, PROJECT, TASK, bad, 'alice/session', lambda _: self.fail('write'), provenance_writes=True)

    def test_unchanged_old_history_is_not_reported_fresh_and_verify_finds_old_edits(self):
        data = self.many(251)
        self.store(data, 'cp1')
        data[0]['title'] = 'A task (retitled)'
        result = b.brief(data, PROJECT, TASK)
        self.assertTrue(result['checkpoint']['newer_activity'])
        newer = result['newer']
        self.assertEqual(newer['coverage'], 'windowed')
        self.assertEqual(newer['other_count'], 0)
        self.assertEqual(newer['fresh_count'], 0)
        self.assertEqual(newer['unverified_count'], 0)
        self.assertEqual(newer['unverified_count'],0)
        data[0]['comments'][1]['text'] = 'Edited old comment'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertEqual(verified['recorded_coverage'], 'retained-across-chain')
            self.assertEqual(verified['changed'], 1)
            self.assertEqual(verified['changed_entry_ids'], [f'{TASK}-cc0'])
            self.assertEqual(verified['unchanged'], 250)
        data[0]['comments'].append(comment('backdated', 'Backdated addition', '2026-09-10T00:00:00Z'))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertEqual(verified['fresh'], 1)
            self.assertEqual(verified['changed'], 1)
            backdated = b.brief(data, PROJECT, TASK)['newer']
            self.assertEqual(backdated['fresh_count'], 1)
            self.assertEqual(backdated['unverified_count'], 0)


    def test_outstanding_directions_visible_when_current_and_dispositions_persist(self):
        import work
        data = rows()
        self.store(data, 'cp0')
        data[0]['comments'].append(comment('dir0', 'Coordinator direction', '2026-09-16T00:00:00Z',
                                           author='coordinator/session'))
        digest = b.snapshot(data, PROJECT, TASK)['entry_digests'][f'{TASK}-cdir0']
        self.store(data, 'cp1', directions=[dict(id=f'{TASK}-cdir0', state='acknowledged', digest=digest)])
        current = b.brief(data, PROJECT, TASK)
        self.assertIsNone(current['newer'])
        self.assertEqual(current['directions']['total'], 1)
        text = b.format_brief(current)
        self.assertIn('Outstanding directions: 1', text)
        self.assertIn(f'{TASK}-cdir0', text)
        self.assertIn('OUTSTANDING DIRECTIONS', current['next_action'])
        item = work.queue(data, 'alice/session', ['--mine'])['items'][0]
        self.assertEqual(item['unresolved_directions'], 1)
        # An ordinary checkpoint (no directions field) must not drop the disposition.
        self.store(data, 'cp2')
        after = b.brief(data, PROJECT, TASK)
        self.assertEqual(after['directions']['total'], 1)
        self.assertEqual(after['directions']['items'][0]['state'], 'acknowledged')
        # Resolution persists across a later ordinary checkpoint too.
        self.store(data, 'cp3', directions=[dict(id=f'{TASK}-cdir0', state='resolved', digest=digest,
                                                 note='Implemented', evidence='commit abc')])
        self.store(data, 'cp4')
        self.assertEqual(b.brief(data, PROJECT, TASK)['directions']['total'], 0)
        # An edit still invalidates the recorded disposition.
        idx = next(i for i, c in enumerate(data[0]['comments']) if c['id'] == 'dir0')
        data[0]['comments'][idx]['text'] = 'Edited'
        self.assertEqual(b.brief(data, PROJECT, TASK)['directions']['total'], 1)

    def test_final_record_stays_within_cap_and_over_cap_is_rejected_without_write(self):
        data = self.many(251)
        big = checkpoint(data, open_items=[dict(id=f'item-{n}', kind='blocker',
                                               text='x' * 400, source='s' * 240) for n in range(100)])
        calls, run = self.writes()
        result = b.save_checkpoint(data, PROJECT, TASK, big, 'alice/session', run, provenance_writes=True)
        self.assertLessEqual(result['bytes'], b.RECORD_MAX)
        self.assertEqual(len(calls), 1)
        stored = calls[0][3]
        payload = json.loads(stored[len(b.PREFIX):])
        self.assertEqual(payload['provenance']['covered'], 251)
        self.assertLessEqual(len(payload['provenance']['digests']), b.DIGEST_WINDOW)
        # The accepted write reads back as a valid checkpoint.
        data[0]['comments'].append(comment('cp1', stored))
        current, invalid = b.checkpoints(data[0])
        self.assertEqual(invalid, [])
        self.assertEqual(current[1]['id'], 'cp1')
        # Server-written records are bounded by the same cap the reader enforces.
        self.assertLessEqual(len(stored.encode('utf-8')), b.RECORD_MAX)
        # A payload that cannot fit even with an empty window is refused before any
        # write, with actionable size guidance.
        oversized = dict(checkpoint(data), summary='z' * 1000, acceptance='a' * 1000, intent='i' * 600,
                         next_action='n' * 600,
                         open_items=[dict(id=f'h-{n}', kind='blocker', text='y' * 400, source='s' * 240) for n in range(100)],
                         resolved=[dict(id=f'r-{n}', reason='q' * 400, evidence='e' * 240) for n in range(100)])
        with self.assertRaisesRegex(ValueError, 'record cap|the limit is 80000'):
            b.save_checkpoint(data, PROJECT, TASK, oversized, 'alice/session', lambda _: self.fail('write'), provenance_writes=True)
        # And the fitting helper refuses a body that cannot fit any window.
        with self.assertRaisesRegex(ValueError, 'record cap'):
            b.fit_provenance({'task': TASK, 'pad': 'p' * (b.RECORD_MAX + 1)}, {'a': '0' * 64})


class ReviewV5Tests(unittest.TestCase):
    """kittrial-5bb.1 review 01a0c715: historical retry, verify coverage honesty,
    merged-record validation."""

    def writes(self):
        calls = []
        return calls, lambda args: (calls.append(args), json.dumps(dict(id=f'cp{len(calls)}')))[1]

    def store(self, data, cid, **changes):
        calls, run = self.writes()
        b.save_checkpoint(data, PROJECT, TASK, checkpoint(data, **changes), 'alice/session', run, provenance_writes=True)
        data[0]['comments'].append(comment(cid, calls[0][3]))
        return json.loads(calls[0][3][len(b.PREFIX):]), run

    def directed(self, count=1):
        data = rows()
        for n in range(count):
            data[0]['comments'].append(comment(f'dir{n}', f'Direction {n}', '2026-09-16T00:00:00Z',
                                               author='coordinator/session'))
        return data

    def save(self, data, cid, payload):
        """Save a payload; append the stored receipt as comment `cid` when written."""
        calls, run = self.writes()
        result = b.save_checkpoint(data, PROJECT, TASK, payload, 'alice/session', run, provenance_writes=True)
        if calls: data[0]['comments'].append(comment(cid, calls[-1][3]))
        return result, calls

    def test_retry_is_independent_of_later_checkpoints_and_edits(self):
        data = self.directed(1)
        p = checkpoint(data)
        first, calls = self.save(data, 'cpA', dict(p))
        self.assertFalse(first['reconciled'])
        self.assertEqual(len(calls), 1)
        # A NEWER checkpoint introduces a carried disposition.
        digest = b.snapshot(data, PROJECT, TASK)['entry_digests'][f'{TASK}-cdir0']
        second, _ = self.save(data, 'cpB', checkpoint(data, directions=[
            dict(id=f'{TASK}-cdir0', state='acknowledged', digest=digest)]))
        self.assertFalse(second['reconciled'])
        # Retrying the ORIGINAL request still reconciles against its own receipt,
        # independent of the later checkpoint.
        retry, retry_calls = self.save(data, 'cpX', dict(p))
        self.assertTrue(retry['reconciled'])
        self.assertEqual(retry['comment_id'], 'cpA')
        self.assertEqual(retry_calls, [])
        # A successfully saved DIRECTION request retried after that direction is
        # edited reconciles on its own receipt instead of failing the digest guard.
        req = checkpoint(data, directions=[dict(id=f'{TASK}-cdir0', state='acknowledged', digest=digest)])
        stored, _ = self.save(data, 'cpC', req)
        self.assertFalse(stored['reconciled'])
        data[0]['comments'][0]['text'] = 'Edited direction text'
        again, again_calls = self.save(data, 'cpY', req)
        self.assertTrue(again['reconciled'])
        self.assertEqual(again['comment_id'], 'cpC')
        self.assertEqual(again_calls, [])
        # A genuinely changed payload is not reconciled.
        changed, changed_calls = self.save(data, 'cpZ', checkpoint(data, summary='Changed summary'))
        self.assertFalse(changed['reconciled'])
        self.assertEqual(len(changed_calls), 1)


    def test_verify_is_honest_beyond_both_bounded_maps(self):
        data = rows()
        for n in range(750):
            data[0]['comments'].append(comment(f'c{n}', f'Comment {n}', '2026-09-17T00:00:00Z'))
        stored, calls = self.save(data, 'cp1', checkpoint(data))
        recorded = json.loads(calls[0][3][len(b.PREFIX):])['provenance']
        self.assertEqual(recorded['covered'], 751)
        self.assertEqual(len(recorded['digests']), b.DIGEST_WINDOW)
        self.assertEqual(len(recorded['older']), b.OLDER_MAX)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            # 251 entries are beyond both bounds: they are NOT relabelled fresh.
            self.assertEqual(verified['coverage'], 'bounded')
            self.assertEqual(verified['unverified'], 251)
            self.assertEqual(verified['fresh'], 0)
            self.assertEqual(verified['unchanged'], 500)
            self.assertEqual(verified['verified_entries'], 500)
            self.assertIn('NOT checked', verified['note'])
            self.assertIn('no shortcut', verified['note'])
        # Brief agrees once activity diverges: unverified, not fresh/other.
        data[0]['title'] = 'A task (retitled)'
        newer = b.brief(data, PROJECT, TASK)['newer']
        self.assertEqual(newer['coverage'], 'windowed')
        self.assertEqual(newer['unverified_count'], 251)
        self.assertEqual(newer['fresh_count'], 0)
        self.assertEqual(newer['other_count'], 0)
        # Editing an entry that is beyond BOTH bounds cannot be proven: it is
        # reported as unverified rather than as a checked change. Pick the entry
        # dynamically, since window membership follows entry-ID order.
        recorded_map = {**recorded['digests'], **recorded['older']}
        unverifiable = next(e['entry_id'] for e in b.snapshot(data, PROJECT, TASK, 'cp1')['entries']
                            if e['entry_id'] not in recorded_map)
        target = next(i for i, c in enumerate(data[0]['comments'])
                      if f'{TASK}-c{c["id"]}' == unverifiable)
        data[0]['comments'][target]['text'] = 'Edited comment beyond both bounds'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertEqual(verified['changed'], 0)
            self.assertEqual(verified['coverage'], 'bounded')
            self.assertEqual(verified['unverified'], 251)
        # Re-anchoring with a fresh checkpoint restores exact coverage (the write
        # path digests the full snapshot, which now also includes the prior
        # checkpoint comment).
        reanchored, _ = self.save(data, 'cp2', checkpoint(data))
        self.assertEqual(reanchored['covered'], 752)
        self.assertFalse(reanchored['reconciled'])

    def test_merged_dispositions_stay_readable_and_overflow_is_refused(self):
        data = rows()
        for n in range(3):
            data[0]['comments'].append(comment(f'dir{n}', f'Direction {n}', '2026-09-16T00:00:00Z',
                                               author='coordinator/session'))
        digests = b.snapshot(data, PROJECT, TASK)['entry_digests']
        def disposition(n, state='resolved'):
            return dict(id=f'{TASK}-cdir{n}', state=state, digest=digests[f'{TASK}-cdir{n}'],
                        note='done', evidence='commit x')
        # Carry 100 resolved dispositions, then add one new resolved disposition:
        # the merged record stays readable and within the cap.
        data[0]['comments'] += [comment('old'+str(n),author='coordinator/session') for n in range(99)]
        data[0]['comments'] += [comment('openn'+str(n),author='coordinator/session') for n in range(100)]+[comment('new',author='coordinator/session')]
        digests = b.entry_digests(b.snapshot(data, PROJECT, TASK))
        many = [dict(disposition(0), id=f'{TASK}-cold{n}', digest=digests[f'{TASK}-cold{n}']) for n in range(99)]
        many.append(disposition(1))
        payload = checkpoint(data, directions=many)
        stored, _ = self.save(data, 'cp1', payload)
        current, invalid = b.checkpoints(data[0])
        self.assertEqual(invalid, [])
        self.assertLessEqual(len(current[0]['directions']), b.DIRECTIONS_MAX)
        self.assertLessEqual(len(current[0].get('carried') or []), b.DIRECTIONS_MAX)
        self.assertLessEqual(len(b.direction_index(current[0])), b.DIRECTIONS_MAX)
        # Adding one more while everything carried is unresolved overflows and is
        # refused with guidance, leaving no native effect.
        open_dirs = [dict(disposition(0), id=f'{TASK}-copenn{n}', digest=digests[f'{TASK}-copenn{n}'], state='acknowledged') for n in range(100)]
        self.save(data, 'cp2', checkpoint(data, directions=open_dirs))
        calls, run = self.writes()
        with self.assertRaisesRegex(ValueError, 'unresolved direction'):
            b.save_checkpoint(data, PROJECT, TASK,
                              checkpoint(data, directions=[dict(disposition(0), id=f'{TASK}-cnew', digest=digests[f'{TASK}-cnew'], state='acknowledged')]),
                              'alice/session', run, provenance_writes=True)
        self.assertEqual(calls, [])


class ReviewV6Tests(unittest.TestCase):
    """kittrial-5bb.1 review 01a0c72c: persistent resolution, truthful history coverage."""

    def writes(self):
        calls = []
        return calls, lambda args: (calls.append(args), json.dumps(dict(id=f'cp{len(calls)}')))[1]

    def save(self, data, cid, payload):
        """Save a payload; the fake transport returns `cid` so stored ids match the
        appended comments and the checkpoint chain stays linked."""
        calls = []
        def run(args):
            calls.append(args)
            return json.dumps(dict(id=cid))
        result = b.save_checkpoint(data, PROJECT, TASK, payload, 'alice/session', run, provenance_writes=True)
        if calls: data[0]['comments'].append(comment(cid, calls[-1][3]))
        return result, calls

    def test_resolutions_persist_beyond_the_latest_payload_cap(self):
        data = rows()
        for n in range(3):
            data[0]['comments'].append(comment(f'dir{n}', f'Direction {n}', '2026-09-16T00:00:00Z',
                                               author='coordinator/session'))
        digests = b.snapshot(data, PROJECT, TASK)['entry_digests']
        head = dict(id=f'{TASK}-cdir0', state='resolved', digest=digests[f'{TASK}-cdir0'],
                    note='done', evidence='commit a')
        # 100 resolutions recorded, then one more: the earliest is retired from the
        # newest payload to respect the cap but must stay authoritatively resolved.
        data[0]['comments'] += [comment('old'+str(n),author='coordinator/session') for n in range(99)]+[comment('new1',author='coordinator/session')]
        digests = b.entry_digests(b.snapshot(data,PROJECT,TASK))
        first = [dict(head, id=f'{TASK}-cold{n}',digest=digests[f'{TASK}-cold{n}']) for n in range(99)] + [head]
        self.save(data, 'cp1', checkpoint(data, directions=first))
        second, _ = self.save(data, 'cp2', checkpoint(data, directions=[
            dict(head, id=f'{TASK}-cnew1',digest=digests[f'{TASK}-cnew1'])]))
        latest = json.loads(data[0]['comments'][-1]['text'][len(b.PREFIX):])
        recorded_ids={d['id'] for d in (latest['directions'] or [])} | {d['id'] for d in (latest.get('carried') or [])}
        # Sanity: the retirement really happened in the bound payload...
        self.assertLess(len(recorded_ids), 101)
        # ...yet the direction is still known resolved, not unacknowledged: only the
        # two never-dispositioned directions remain outstanding.
        result = b.brief(data, PROJECT, TASK)
        self.assertEqual(result['directions']['total'], 2)
        self.assertNotIn(f'{TASK}-cdir0', {i['entry_id'] for i in result['directions']['items']})
        # An unresolved direction still survives, and an edit alone re-flags its own
        # resolution without disturbing others: dir1 (acknowledged) and dir2
        # (never dispositioned) were already outstanding; the edited dir0 joins them.
        self.save(data, 'cp3', checkpoint(data, directions=[
            dict(id=f'{TASK}-cdir1', state='acknowledged', digest=digests[f'{TASK}-cdir1'])]))
        self.assertEqual(b.brief(data, PROJECT, TASK)['directions']['total'], 2)
        idx=next(i for i,c in enumerate(data[0]['comments']) if c['id']=='dir0')
        data[0]['comments'][idx]['text']='Edited direction'
        after=b.brief(data, PROJECT, TASK)
        self.assertEqual(after['directions']['total'], 3)
        states={i['entry_id']:i['state'] for i in after['directions']['items']}
        self.assertEqual(states[f'{TASK}-cdir0'], 'resolved')
        # The accepted records remain bounded and readable.
        current, invalid = b.checkpoints(data[0])
        self.assertEqual(invalid, [])
        self.assertLessEqual(len(b.direction_index(current[0])), b.DIRECTIONS_MAX)


    def test_legacy_and_never_recorded_history_are_reported_unknown(self):
        # A legacy checkpoint with no provenance must not claim verification.
        data = rows()
        legacy = dict(schema_version=1, task=TASK, previous=None,
                      activity_cursor=b.activity_cursor(b.snapshot(data, PROJECT, TASK)),
                      source_commit='', branch='', intent='i', acceptance='a', summary='s', next_action='n',
                      open_items=[], resolved=[])
        data[0]['comments'].append(comment('cp1', b.PREFIX + canonical_bytes(legacy).decode()))
        data[0]['comments'].append(comment('late', 'Late entry', '2026-09-16T00:00:00Z'))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertEqual(verified['coverage'], 'unknown')
            self.assertEqual(verified['verified_entries'], 0)
            self.assertEqual(verified['fresh'], 0)
            self.assertEqual(verified['unchanged'], 0)
            self.assertEqual(verified['changed'], 0)
            self.assertGreater(verified['unverified'], 0)
            self.assertIn('NOT checked', verified['note'])
        # With evidence: a 751-entry history where evidence has gaps must not claim
        # to have verified never-recorded entries, and publishing another checkpoint
        # does not pretend to either.
        data = rows()
        for n in range(750):
            data[0]['comments'].append(comment(f'c{n}', f'Comment {n}', '2026-09-17T00:00:00Z'))
        first, _ = self.save(data, 'cpE1', checkpoint(data))
        # ...and publishing another checkpoint does NOT pretend to verify entries no
        # checkpoint ever recorded: the count stays honest.
        self.save(data, 'cpE2', checkpoint(data))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertEqual(verified['coverage'], 'bounded')
            self.assertGreater(verified['unverified'], 0)
            self.assertEqual(verified['fresh'], 0)
            self.assertIn('no shortcut', verified['note'])
            self.assertIn('NOT checked', verified['note'])
        # An edit to an entry that IS covered by retained evidence is detected.
        exact, trunc, _ = b.chain_evidence(b.checkpoint_history(data[0]))
        cp_ids = {f'{TASK}-c{c["id"]}' for c in data[0]['comments'] if str(c.get('text','')).startswith(b.PREFIX)}
        covered = next(e['entry_id'] for e in b.snapshot(data, PROJECT, TASK, 'cpE2')['entries']
                       if (e['entry_id'] in exact or e['entry_id'] in trunc) and e['entry_id'] not in cp_ids)
        target = next(i for i, c in enumerate(data[0]['comments']) if f'{TASK}-c{c["id"]}' == covered)
        data[0]['comments'][target]['text'] = 'Edited covered entry'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            def run(args):
                return '\n'.join(json.dumps(r) for r in data)
            verified = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'checkpoint',
                                            [TASK, '--verify'], {}, run))
            self.assertGreaterEqual(verified['changed'], 1)
            self.assertIn(covered, verified['changed_entry_ids'])


class HistoryTests(unittest.TestCase):
    def test_order_uses_instants_when_fractional_seconds_differ(self):
        data = rows()
        data[0]['comments'] = [comment('later', stamp='2026-09-15T10:00:00.500Z'),
                               comment('earlier', stamp='2026-09-15T10:00:00Z')]
        page = b.history_page(b.snapshot(data, PROJECT, TASK), PROJECT, TASK)
        self.assertEqual([e['entry_id'] for e in page['entries']],
                         [TASK + '-cearlier', TASK + '-clater'])

    def test_tied_timestamps_paginate_without_gaps_or_duplicate_entries(self):
        data = rows()
        data[0]['comments'] = [comment(n) for n in reversed(range(23))]
        snap = b.snapshot(data, PROJECT, TASK)
        cursor = None
        delivered = []
        while True:
            page = b.history_page(snap, PROJECT, TASK, limit=3, cursor=cursor)
            delivered.extend(e['entry_id'] for e in page['entries'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(delivered, [e['entry_id'] for e in snap['entries']])
        self.assertEqual(len(set(delivered)), 23)

    def test_snapshot_tie_break_is_the_stable_entry_id(self):
        """A released line: equal timestamps order by entry ID (review mutant M2).

        Numeric comment IDs sort numerically while they are being built, so entry-ID
        order is NOT the order the entries were built in. Dropping the second key of
        the snapshot sort leaves the build order (9, 10, zed) and is caught here.
        """
        data = rows()
        data[0]['comments'] = [comment('10'), comment('9'), comment('zed')]
        snap = b.snapshot(data, PROJECT, TASK)
        self.assertEqual([e['entry_id'] for e in snap['entries']],
                         [TASK + '-c10', TASK + '-c9', TASK + '-czed'])
        # Pagination follows the same tie-break, one entry per page.
        cursor = None
        delivered = []
        while True:
            page = b.history_page(snap, PROJECT, TASK, limit=1, cursor=cursor)
            delivered.extend(e['entry_id'] for e in page['entries'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(delivered, [e['entry_id'] for e in snap['entries']])

    def test_since_requires_timezone_and_is_inclusive_with_offset(self):
        snap = b.snapshot(rows(), PROJECT, TASK)
        for invalid in ('2026-09-15', '2026-09-15T10:00:00', 'yesterday'):
            with self.assertRaises(ValueError):
                b.history_page(snap, PROJECT, TASK, since=invalid)
        page = b.history_page(snap, PROJECT, TASK, since='2026-09-15T06:00:00-04:00')
        self.assertEqual(page['total_entries'], 1)
        self.assertTrue(page['since_inclusive'])
        self.assertEqual(b.history_page(snap, PROJECT, TASK, since='2026-09-15T10:00:00.001Z')['total_entries'], 0)

    def test_large_unicode_and_control_text_reconstructs_exactly(self):
        data = rows()
        body = ('😀漢字\n\t"\\' * 300) + 'tail'
        data[0]['comments'] = [comment('huge', body), comment('last', 'following entry')]
        snap = b.snapshot(data, PROJECT, TASK)
        cursor = None
        reconstructed = {}
        for _ in range(200):
            page = b.history_page(snap, PROJECT, TASK, cursor=cursor, body_budget=256)
            self.assertTrue(page['entries'])
            self.assertLessEqual(sum(len(json.dumps(e['body'], ensure_ascii=False).encode()) - 2 for e in page['entries']), 256)
            for entry in page['entries']:
                previous = reconstructed.get(entry['entry_id'], '')
                self.assertEqual(entry['body_offset'], len(previous))
                reconstructed[entry['entry_id']] = previous + entry['body']
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual(reconstructed, {TASK + '-chuge': body, TASK + '-clast': 'following entry'})

    def test_malformed_cross_task_and_cross_snapshot_cursor_rejected(self):
        data = rows()
        data[0]['comments'].append(comment('second'))
        snap = b.snapshot(data, PROJECT, TASK)
        cursor = b.history_page(snap, PROJECT, TASK, limit=1)['next_cursor']
        decoded = b.untoken(cursor)
        bad = ['!', b.token([]), b.token(dict(decoded, task='trial-other')),
               b.token(dict(decoded, project='other')), b.token(dict(decoded, snapshot='0' * 64)),
               b.token(dict(decoded, index=-1)), b.token(dict(decoded, offset=True)),
               b.token(dict(decoded, index=999)), b.token(dict(decoded, extra=1))]
        for value in bad:
            with self.subTest(cursor=value), self.assertRaises(ValueError):
                b.history_page(snap, PROJECT, TASK, cursor=value)

    def test_cache_continuation_retains_snapshot_despite_live_edits_and_late_arrivals(self):
        data = rows()
        data[0]['comments'].append(comment('second', 'Original second'))
        calls = []
        def run(args):
            calls.append(args)
            return '\n'.join(json.dumps(row) for row in data)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            first = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'history', [TASK, '--limit', '1'], {}, run))
            data[0]['comments'][1]['text'] = 'Edited second'
            data[0]['comments'].append(comment('late', 'Late arrival', '2026-09-14T00:00:00Z'))
            second = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'history', [TASK, '--cursor', first['next_cursor']], {}, run))
            self.assertEqual(len(calls), 1)
            self.assertEqual(second['entries'][0]['body'], 'Original second')
            self.assertEqual(second['snapshot'], first['snapshot'])
            refreshed = json.loads(b.execute(path, path, PROJECT, 'alice/session', 'history', [TASK], {}, run))
            self.assertEqual(refreshed['total_entries'], 3)
            self.assertNotEqual(refreshed['snapshot'], first['snapshot'])
            self.assertIn('Edited second', [e['body'] for e in refreshed['entries']])
            cache = path / '.history-snapshots' / (first['snapshot'] + '.json')
            cache.unlink()
            with self.assertRaisesRegex(ValueError, 'unavailable/expired'):
                b.execute(path, path, PROJECT, 'alice/session', 'history', [TASK, '--cursor', first['next_cursor']], {}, run)


class RecentHistoryTests(unittest.TestCase):
    """Newest-first, kind-filtered and checkpoint-relative reads (kittrial-5bb.8)."""

    def _event(self, data, cid, stamp=STAMP):
        data.append(dict(id=cid, issue_type='event', title='State change', description='Event body',
                         created_at=stamp, created_by='bob/session',
                         dependencies=[dict(type='parent-child', depends_on_id=TASK)]))

    def test_recent_pages_newest_first_without_gaps_or_duplicates(self):
        data = rows()
        data[0]['comments'] = [comment(n) for n in range(23)]
        snap = b.snapshot(data, PROJECT, TASK)
        cursor = None
        delivered = []
        while True:
            page = b.history_page(snap, PROJECT, TASK, recent=3, cursor=cursor)
            self.assertEqual(page['order'], 'newest-first')
            self.assertEqual(len(page['entries']) <= 3, True)
            delivered.extend(e['entry_id'] for e in page['entries'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(delivered, list(reversed([e['entry_id'] for e in snap['entries']])))
        self.assertEqual(len(set(delivered)), len(snap['entries']))

    def test_last_is_an_alias_of_recent_and_limit_is_refused_beside_it(self):
        data = rows()
        data[0]['comments'] = [comment(n) for n in range(4)]
        snap = b.snapshot(data, PROJECT, TASK)
        recent = b.parse_args('history', [TASK, '--recent', '3'])
        last = b.parse_args('history', [TASK, '--last', '3'])
        self.assertEqual((recent.recent, recent.limit), (3, 3))
        self.assertEqual((last.recent, last.limit), (3, 3))
        self.assertEqual(b.parse_args('history', [TASK]).limit, 5)
        for args in ([TASK, '--limit', '2', '--recent', '3'], [TASK, '--recent', '2', '--last', '3']):
            with self.subTest(args=args), self.assertRaises(ValueError):
                b.parse_args('history', args)
        page = b.history_page(snap, PROJECT, TASK, recent=2)
        self.assertEqual([e['entry_id'] for e in page['entries']],
                         [snap['entries'][-1]['entry_id'], snap['entries'][-2]['entry_id']])
        self.assertEqual((page['snapshot_entries'], page['total_entries'], page['omitted_entries']),
                         (4, 4, 0))

    def test_kind_filter_and_cursor_binding(self):
        data = rows()
        data[0]['comments'] = [comment(n) for n in range(3)]
        self._event(data, TASK + '.e1')
        self._event(data, TASK + '.e2')
        snap = b.snapshot(data, PROJECT, TASK)
        comments = b.history_page(snap, PROJECT, TASK, kind='comment', limit=1)
        events = b.history_page(snap, PROJECT, TASK, kind='event')
        self.assertEqual(comments['kind'], 'comment')
        self.assertEqual(events['kind'], 'event')
        self.assertTrue(all(e['kind'] == 'comment' for e in comments['entries']))
        self.assertTrue(all(e['kind'] == 'event' for e in events['entries']))
        self.assertEqual(len(events['entries']), 2)
        self.assertEqual(events['omitted_entries'], events['snapshot_entries'] - events['total_entries'])
        with self.assertRaises(ValueError):
            b.history_page(snap, PROJECT, TASK, kind='bogus')
        # A cursor written under one kind filter cannot silently continue another.
        with self.assertRaisesRegex(ValueError, 'Cursor --kind mismatch'):
            b.history_page(snap, PROJECT, TASK, kind='event', cursor=comments['next_cursor'])
        following = b.history_page(snap, PROJECT, TASK, cursor=comments['next_cursor'])
        self.assertEqual(following['kind'], 'comment')
        self.assertTrue(all(e['kind'] == 'comment' for e in following['entries']))

    def test_since_checkpoint_is_the_activity_the_checkpoint_did_not_incorporate(self):
        data = rows()
        # A comment tied with the checkpoint timestamp and ordered after its entry, but
        # written BEFORE the checkpoint: recorded provenance proves it is incorporated.
        data[0]['comments'].append(comment('cp1x', 'Tied but incorporated'))
        save_cp(data, 'cp1')
        data[0]['comments'].append(comment('after', 'After the checkpoint',
                                           stamp='2026-09-15T11:00:00Z'))
        # A late backdated arrival and an edit since the checkpoint are activity the
        # checkpoint did not incorporate, even though they sort before its entry.
        data[0]['comments'].append(comment('late', 'Late backdated arrival',
                                           stamp='2026-09-15T09:00:00Z'))
        next(c for c in data[0]['comments'] if c['id'] == 'first')['text'] = 'Edited after the checkpoint'
        snap = b.snapshot(data, PROJECT, TASK)
        page = b.history_page(snap, PROJECT, TASK, since_checkpoint=True)
        self.assertEqual(page['since_checkpoint'], 'cp1')
        self.assertEqual([e['entry_id'] for e in page['entries']],
                         [TASK + '-clate', TASK + '-cfirst', TASK + '-cafter'])
        self.assertEqual(page['omitted_entries'], page['snapshot_entries'] - page['total_entries'])
        # The boundary binds a continuation: a plain cursor cannot start applying it.
        plain = b.history_page(snap, PROJECT, TASK, limit=1)
        with self.assertRaisesRegex(ValueError, 'Cursor --since-checkpoint mismatch'):
            b.history_page(snap, PROJECT, TASK, since_checkpoint=True, cursor=plain['next_cursor'])
        continued = b.history_page(snap, PROJECT, TASK, cursor=page['next_cursor']) \
            if page['next_cursor'] else page
        self.assertEqual(continued['since_checkpoint'], 'cp1')
        # A legacy checkpoint records no provenance, so the same tie rule as the
        # direction read applies: an entry ordered after the checkpoint entry and not
        # provably incorporated is retained rather than hidden.
        legacy = rows()
        append_checkpoint(legacy, 'cpL', checkpoint(legacy))
        legacy[0]['comments'].append(comment('after2', 'After legacy', stamp='2026-09-15T11:00:00Z'))
        legacy_snap = b.snapshot(legacy, PROJECT, TASK)
        legacy_page = b.history_page(legacy_snap, PROJECT, TASK, since_checkpoint=True)
        self.assertEqual([e['entry_id'] for e in legacy_page['entries']],
                         [TASK + '-cfirst', TASK + '-cafter2'])

    def test_since_checkpoint_without_a_checkpoint_reads_everything_and_says_so(self):
        snap = b.snapshot(rows(), PROJECT, TASK)
        page = b.history_page(snap, PROJECT, TASK, since_checkpoint=True)
        self.assertIsNone(page['since_checkpoint'])
        self.assertEqual(page['total_entries'], len(snap['entries']))
        self.assertEqual(page['omitted_entries'], 0)
        self.assertIsNone(page['checkpoint_coverage'])
        self.assertIsNone(page['checkpoint_note'])

    def _two_checkpoints(self):
        """Two checkpoints by the holder, then an edit of a comment from BEFORE the
        first checkpoint, an edit of one between them, a late backdated arrival and a
        new one (review F1 case I)."""
        data = rows()
        data[0]['comments'] = [comment('a1', 'a1 body', author='eve/session')]
        save_cp(data, 'cp1')
        data[0]['comments'].append(comment('b1', 'b1 body', '2026-09-15T10:30:00Z', 'eve/session'))
        save_cp(data, 'cp2')
        next(c for c in data[0]['comments'] if c['id'] == 'a1')['text'] = 'a1 EDITED after cp2'
        next(c for c in data[0]['comments'] if c['id'] == 'b1')['text'] = 'b1 EDITED after cp2'
        data[0]['comments'].append(comment('late', 'late backdated', '2026-09-15T09:00:00Z', 'eve/session'))
        data[0]['comments'].append(comment('new', 'new after cp2', '2026-09-15T11:00:00Z', 'eve/session'))
        return data

    def test_since_checkpoint_uses_the_chain_retained_evidence(self):
        """The newest record holds only a delta once an earlier checkpoint exists, so a
        record-local map must not be the whole answer (review F1, case I)."""
        data = self._two_checkpoints()
        snap = b.snapshot(data, PROJECT, TASK)
        view = b.latest_checkpoint(snap)
        # The record's own map is a delta; the read uses the chain's retained evidence.
        self.assertLess(view['record_provenance']['verifiable'], view['provenance']['verifiable'])
        # a1, the first checkpoint's own record and b1.
        self.assertEqual(view['provenance']['covered'], 3)
        page = b.history_page(snap, PROJECT, TASK, since_checkpoint=True)
        self.assertEqual(page['since_checkpoint'], 'cp2')
        self.assertEqual([e['entry_id'] for e in page['entries']],
                         [TASK + '-clate', TASK + '-ca1', TASK + '-cb1', TASK + '-cnew'])
        self.assertEqual(page['checkpoint_coverage'], 'snapshot')
        self.assertEqual(page['unverified_entries'], 0)
        self.assertIn('re-verifies every entry', page['checkpoint_note'])

    def test_since_checkpoint_legacy_record_states_what_it_cannot_see(self):
        """A legacy record has no per-entry evidence: the released timestamp rule
        applies and the answer says plainly what it cannot show (review F1)."""
        data = rows()
        append_checkpoint(data, 'cpL', checkpoint(data))
        # Arrivals at the checkpoint's own second: one whose entry ID sorts BEFORE the
        # checkpoint entry (order alone would hide it) and one after. The released brief
        # lists both, so this read must too.
        data[0]['comments'].append(comment('a1', 'same second, lower id', STAMP, 'eve/session'))
        data[0]['comments'].append(comment('same', 'same second, higher id', STAMP, 'eve/session'))
        # An arrival backdated to before the checkpoint, and an edit of an earlier
        # comment: neither can be seen without per-entry evidence.
        data[0]['comments'].append(comment('late2', 'late backdated', '2026-09-15T09:00:00Z', 'eve/session'))
        next(c for c in data[0]['comments'] if c['id'] == 'first')['text'] = 'first EDITED after cpL'
        snap = b.snapshot(data, PROJECT, TASK)
        page = b.history_page(snap, PROJECT, TASK, since_checkpoint=True)
        self.assertEqual([e['entry_id'] for e in page['entries']],
                         [TASK + '-ca1', TASK + '-cfirst', TASK + '-csame'])
        self.assertNotIn(TASK + '-clate2', [e['entry_id'] for e in page['entries']])
        self.assertEqual(page['checkpoint_coverage'], 'timestamp')
        self.assertEqual(page['unverified_entries'], 0)
        self.assertIn('legacy record', page['checkpoint_note'])
        self.assertIn('CANNOT be seen', page['checkpoint_note'])
        self.assertEqual(page['checkpoint_author']['text'], 'alice/session')

    def test_since_checkpoint_beyond_the_provenance_window_reports_coverage(self):
        """More entries than one record's retained evidence: the read still surfaces
        every edit it can prove and reports the coverage and unverified count it cannot
        (review F1, c3b)."""
        data = rows()
        data[0]['comments'] = [comment('c%04d' % n, 'body %d' % n,
                                       '2026-09-15T10:00:%02dZ' % (n % 60)) for n in range(501)]
        save_cp(data, 'cpB')
        data[0]['comments'].append(comment('latebig', 'late backdated', '2026-09-14T00:00:00Z', 'eve/session'))
        # An arrival in the checkpoint's own second whose entry ID sorts AFTER the
        # checkpoint entry: the ordering baseline retains it even though the bounded
        # evidence cannot classify it.
        data[0]['comments'].append(comment('zzsame', 'same second as the checkpoint', STAMP, 'eve/session'))
        next(c for c in data[0]['comments'] if c['id'] == 'c0400')['text'] = 'c0400 EDITED'
        next(c for c in data[0]['comments'] if c['id'] == 'c0000')['text'] = 'c0000 EDITED (beyond both windows)'
        snap = b.snapshot(data, PROJECT, TASK)
        page = b.history_page(snap, PROJECT, TASK, since_checkpoint=True)
        delivered = [e['entry_id'] for e in page['entries']]
        self.assertIn(TASK + '-cc0400', delivered)          # an edit inside the window
        self.assertIn(TASK + '-czzsame', delivered)         # a same-second arrival after the baseline
        self.assertNotIn(TASK + '-cc0000', delivered)       # beyond both recorded bounds
        self.assertEqual(page['checkpoint_coverage'], 'windowed')
        self.assertGreater(page['unverified_entries'], 0)
        self.assertIn('backdated', page['checkpoint_note'])
        self.assertIn('no per-entry evidence', page['checkpoint_note'])
        self.assertIn('--verify', page['checkpoint_note'])
        # The window that produced the coverage is the documented one.
        state = b.snapshot_checkpoints(snap)
        view = b.checkpoint_view(snap, state, len(state['history']) - 1)
        self.assertEqual(view['provenance']['covered'], 501)
        self.assertEqual(view['provenance']['verifiable'], b.DIGEST_WINDOW + b.OLDER_MAX)
        # G2: only entries that sort BEFORE the baseline can be hidden by this read. The
        # unverified same-second arrival after the checkpoint is returned, so it must not
        # be counted as hidden.
        boundary = next(i for i, entry in enumerate(snap['entries'])
                        if entry['entry_id'] == TASK + '-ccpB')
        expected = sum(1 for i, entry in enumerate(snap['entries'])
                       if i < boundary and b.classify_entry(entry, view['provenance']) == 'unverified')
        self.assertEqual(page['unverified_entries'], expected)
        # --recent on the same read must not refuse; it pages it newest-first.
        newest = b.history_page(snap, PROJECT, TASK, since_checkpoint=True, recent=5)
        self.assertEqual(newest['checkpoint_coverage'], 'windowed')
        self.assertEqual(newest['total_entries'], page['total_entries'])

    def test_since_checkpoint_names_whose_checkpoint_and_the_readers_own(self):
        """The baseline is the newest valid checkpoint BY ANYONE; the answer names it,
        and --since-my-checkpoint reads from the caller's own newest (review F3)."""
        data = rows()
        data[0]['comments'] = [comment('a1')]
        save_cp(data, 'cpAlice')
        data[0]['comments'].append(comment('mid', 'between the checkpoints', '2026-09-15T10:30:00Z'))
        save_cp(data, 'cpEve', previous='cpAlice')
        # The comment's native author is the actor that wrote the checkpoint.
        data[0]['comments'][-1]['author'] = 'bob/session'
        for n in range(6):
            data[0]['comments'].append(comment('after%d' % n, 'after cpEve', '2026-09-15T11:0%d:00Z' % n))
        snap = b.snapshot(data, PROJECT, TASK)
        anyone = b.history_page(snap, PROJECT, TASK, since_checkpoint=True)
        self.assertEqual(anyone['since_checkpoint'], 'cpEve')
        self.assertEqual(anyone['checkpoint_author']['text'], 'bob/session')
        self.assertEqual(anyone['checkpoint_timestamp'], STAMP)
        self.assertTrue(anyone['checkpoint_note'].startswith('newest valid checkpoint, by anyone:'))
        self.assertNotIn(TASK + '-cmid', [e['entry_id'] for e in anyone['entries']])
        mine = b.history_page(snap, PROJECT, TASK, since_checkpoint=True, actor='alice/session',
                              since_my_checkpoint=True, limit=1)
        self.assertEqual(mine['since_checkpoint'], 'cpAlice')
        self.assertEqual(mine['checkpoint_author']['text'], 'alice/session')
        self.assertTrue(mine['checkpoint_note'].startswith('your newest valid checkpoint:'))
        delivered = [e['entry_id'] for e in mine['entries']]
        cursor = mine['next_cursor']
        while cursor:
            page = b.history_page(snap, PROJECT, TASK, cursor=cursor)
            self.assertEqual(page['since_checkpoint'], 'cpAlice')
            # The continuation carries which baseline the caller asked for (G1).
            self.assertTrue(page['checkpoint_note'].startswith('your newest valid checkpoint:'))
            delivered.extend(e['entry_id'] for e in page['entries'])
            cursor = page['next_cursor']
        # Everything hal has not incorporated, including eve's own checkpoint record.
        self.assertEqual(delivered, [TASK + '-ccpEve', TASK + '-cmid']
                         + [TASK + '-cafter%d' % n for n in range(6)])
        # An actor that never wrote a checkpoint gets no baseline, not another's, and
        # the read says so in a note instead of staying silent (G4).
        self.assertIsNone(b.latest_checkpoint(snap, actor='carol/session'))
        alone = b.history_page(snap, PROJECT, TASK, actor='carol/session', since_my_checkpoint=True)
        self.assertIsNone(alone['since_checkpoint'])
        self.assertIn('no checkpoint of your own', alone['checkpoint_note'])
        self.assertIn('--since-my-checkpoint', alone['checkpoint_note'])
        self.assertEqual(alone['total_entries'], len(snap['entries']))
        # The continuation keeps the baseline-free selection even without the repeated
        # selector: it must never fall back to another actor's checkpoint (G4).
        cursor = alone['next_cursor']
        self.assertTrue(cursor)
        while cursor:
            page = b.history_page(snap, PROJECT, TASK, cursor=cursor)
            self.assertIsNone(page['since_checkpoint'])
            self.assertIn('no checkpoint of your own', page['checkpoint_note'])
            cursor = page['next_cursor']
        with self.assertRaisesRegex(ValueError, 'requires a caller actor'):
            b.history_page(snap, PROJECT, TASK, since_my_checkpoint=True)

    def test_recent_on_an_empty_selection_answers_like_the_plain_read(self):
        """The ordinary poller case: nothing new answers total_entries 0, not a refusal
        (review F2)."""
        empty = rows()
        empty[0]['comments'] = []
        empty_snap = b.snapshot(empty, PROJECT, TASK)
        cases = [dict(recent=5), dict(recent=5, kind='event'),
                 dict(recent=5, since='2027-01-01T00:00:00Z')]
        for case in cases:
            with self.subTest(case=case):
                page = b.history_page(empty_snap, PROJECT, TASK, **case)
                self.assertEqual(page['entries'], [])
                self.assertEqual(page['total_entries'], 0)
                self.assertEqual(page['omitted_entries'], 0)
                self.assertIsNone(page['next_cursor'])
                self.assertEqual(page['order'], 'newest-first')
        # A checkpoint with nothing new since it is the same answer.
        data = rows()
        data[0]['comments'] = [comment('a1')]
        save_cp(data, 'cp1')
        settled = b.snapshot(data, PROJECT, TASK)
        page = b.history_page(settled, PROJECT, TASK, since_checkpoint=True, recent=5)
        self.assertEqual(page['total_entries'], 0)
        self.assertIsNone(page['next_cursor'])
        self.assertEqual(page['since_checkpoint'], 'cp1')
        # The same read without --recent answers identically, as the review requires.
        plain = b.history_page(settled, PROJECT, TASK, since_checkpoint=True)
        self.assertEqual((plain['total_entries'], plain['entries'], page['entries']), (0, [], []))

    def test_recent_above_the_cap_names_recent(self):
        """The refusal names the option the caller gave, and the cap is documented
        (review F7)."""
        data = rows()
        data[0]['comments'] = [comment(n) for n in range(3)]
        snap = b.snapshot(data, PROJECT, TASK)
        for value in (0, 50):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r'--recent/--last must be 1\.\.20'):
                b.history_page(snap, PROJECT, TASK, recent=value, limit=value)
        # parse_args mirrors --recent into the page size, so the limit check must not
        # fire first and misname the option.
        parsed = b.parse_args('history', [TASK, '--recent', '50'])
        self.assertEqual((parsed.recent, parsed.limit), (50, 50))
        with self.assertRaisesRegex(ValueError, r'--recent/--last must be 1\.\.20'):
            b.history_page(snap, PROJECT, TASK, parsed.limit, None, None, 4000,
                           parsed.recent, None, parsed.since_checkpoint)
        import work
        history = work.help_payload('history')
        self.assertIn('1..20', history['limits']['recent/last'])
        self.assertIn('1..20', ' '.join(history['notes']))

    def test_released_oldest_first_cursor_keeps_its_meaning(self):
        data = rows()
        data[0]['comments'] = [comment(n) for n in range(3)]
        snap = b.snapshot(data, PROJECT, TASK)
        legacy = b.token({'v': 1, 'kind': 'history', 'project': PROJECT, 'task': TASK,
                          'snapshot': b.content_hash(snap), 'since': None, 'index': 1, 'offset': 0})
        page = b.history_page(snap, PROJECT, TASK, cursor=legacy)
        self.assertEqual(page['order'], 'oldest-first')
        self.assertEqual([e['entry_id'] for e in page['entries']],
                         [e['entry_id'] for e in snap['entries'][1:]])
        # A plain page still emits the released token shape.
        plain = b.history_page(snap, PROJECT, TASK, limit=1)
        self.assertEqual(set(b.untoken(plain['next_cursor'])),
                         {'v', 'kind', 'project', 'task', 'snapshot', 'since', 'index', 'offset'})
        # The direction binds the cursor: --recent cannot continue an oldest-first page.
        with self.assertRaisesRegex(ValueError, 'Cursor direction mismatch'):
            b.history_page(snap, PROJECT, TASK, recent=2, cursor=plain['next_cursor'])

    def test_newest_first_long_unicode_body_reconstructs_exactly(self):
        data = rows()
        body = ('😀漢字\n\t"\\' * 300) + 'tail'
        data[0]['comments'] = [comment('huge', body), comment('last', 'following entry')]
        snap = b.snapshot(data, PROJECT, TASK)
        cursor = None
        reconstructed = {}
        for _ in range(200):
            page = b.history_page(snap, PROJECT, TASK, recent=1, cursor=cursor, body_budget=256)
            self.assertTrue(page['entries'])
            for entry in page['entries']:
                previous = reconstructed.get(entry['entry_id'], '')
                self.assertEqual(entry['body_offset'], len(previous))
                reconstructed[entry['entry_id']] = previous + entry['body']
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual(reconstructed, {TASK + '-chuge': body, TASK + '-clast': 'following entry'})


class FullContextAndLatestCheckpointTests(unittest.TestCase):
    def test_brief_full_reports_unclipped_context_and_omission_counts(self):
        data = rows()
        data[0]['title'] = 'T' * 250
        data[0]['description'] = 'I' * 700
        compact = b.brief(data, PROJECT, TASK)
        result = b.brief(data, PROJECT, TASK, full=True)
        self.assertNotIn('full_context', compact)
        full = result['full_context']
        self.assertEqual(full['title'], 'T' * 250)
        self.assertEqual(full['intent'], 'I' * 700)
        self.assertEqual(full['omission_counts']['title'], compact['title']['omitted_chars'])
        self.assertEqual(full['omission_counts']['title'], 50)
        self.assertEqual(full['omission_counts']['intent'], 100)
        # The compact fields themselves are unchanged: the full read is additive.
        self.assertEqual(result['title'], compact['title'])
        self.assertIn('T' * 250, b.format_brief(result))
        self.assertTrue(b.parse_args('brief', [TASK, '--full']).full)

    def test_brief_full_is_bounded_and_escapes_control_characters(self):
        """A hostile description cannot make one --full answer unbounded, and the block
        adds no raw control character the compact read did not already carry (review F4)."""
        data = rows()
        data[0]['description'] = 'A\x1bB\x07C' + 'x' * 100000
        compact = b.brief(data, PROJECT, TASK)
        result = b.brief(data, PROJECT, TASK, full=True)
        block = result['full_context']
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertLess(len(encoded.encode()), 3 * b.FULL_CONTEXT_BUDGET)
        self.assertLessEqual(len(block['intent']), b.FULL_FIELD_BUDGET)
        self.assertGreater(block['full_omitted_chars']['intent'], 90000)
        self.assertEqual(block['truncated'], ['intent'])
        self.assertFalse(block['complete'])
        self.assertEqual(block['context_budget'], b.FULL_CONTEXT_BUDGET)
        self.assertIn('show TASK', block['note'])
        # Control characters are escaped exactly as the JSON form escapes them.
        self.assertNotIn('\x1b', encoded)
        self.assertNotIn('\x07', encoded)
        self.assertIn('\\u001b', encoded)
        rendered = b.format_brief(result)
        self.assertEqual(rendered.count('\x1b'), b.format_brief(compact).count('\x1b'))
        self.assertEqual(rendered.count('\x07'), b.format_brief(compact).count('\x07'))
        self.assertLess(max(len(line) for line in rendered.split('\n')), b.FULL_CONTEXT_BUDGET + 200)
        # A small task is still complete: the bound only bites when it has to.
        modest = b.brief(rows(), PROJECT, TASK, full=True)['full_context']
        self.assertTrue(modest['complete'])
        self.assertEqual(modest['truncated'], [])
        self.assertEqual(modest['full_omitted_chars']['title'], 0)

    def test_full_omitted_chars_counts_source_characters_not_escapes(self):
        """G5: one ESC is one source character and six wire characters. The cap is measured
        on the escaped text, but what it removed is reported in source characters."""
        data = rows()
        data[0]['description'] = '\x1b' * 100000
        block = b.brief(data, PROJECT, TASK, full=True)['full_context']
        escaped = block['intent']
        # Every source character kept here is one ESC, which is six wire characters.
        kept_source = len(escaped) // 6
        self.assertGreater(kept_source, 0)
        self.assertEqual(len(escaped) % 6, 0)
        self.assertEqual(block['full_omitted_chars']['intent'], 100000 - kept_source)
        self.assertEqual(block['full_omitted_chars']['intent'] + kept_source, 100000)
        # The old escaped-character unit reported several hundred thousand.
        self.assertLess(block['full_omitted_chars']['intent'], 100000)

    def test_checkpoint_latest_reads_one_record_and_names_its_coverage(self):
        data = rows()
        run = lambda argv: '\n'.join(json.dumps(row) for row in data)
        empty = json.loads(b.execute(Path('.'), Path('.'), PROJECT, 'alice/session', 'checkpoint',
                                     [TASK, '--latest'], {}, run))
        self.assertIsNone(empty['checkpoint'])
        self.assertIn('unknown, not zero', empty['note'])
        save_cp(data, 'cp1')
        latest = json.loads(b.execute(Path('.'), Path('.'), PROJECT, 'alice/session', 'checkpoint',
                                      [TASK, '--latest'], {}, run))
        self.assertEqual(latest['checkpoint']['comment_id'], 'cp1')
        self.assertEqual(latest['checkpoint']['source_commit'], 'abc123')
        self.assertEqual(latest['checkpoint']['open_items_total'], 0)
        self.assertEqual(latest['coverage'], 'provenance')
        self.assertIsNotNone(latest['provenance'])
        self.assertIsNone(latest['provenance_digests'])
        # A legacy record (no recorded provenance) is reported as legacy, not guessed.
        data2 = rows()
        append_checkpoint(data2, 'cpL', checkpoint(data2))
        legacy = json.loads(b.execute(Path('.'), Path('.'), PROJECT, 'alice/session', 'checkpoint',
                                      [TASK, '--latest'], {}, lambda argv: '\n'.join(json.dumps(r) for r in data2)))
        self.assertEqual(legacy['checkpoint']['comment_id'], 'cpL')
        self.assertEqual(legacy['coverage'], 'legacy')
        self.assertIsNone(legacy['provenance'])

    def test_checkpoint_latest_is_bounded_and_returns_the_map_on_request(self):
        """A long task's provenance is tens of kilobytes: counts by default, the map on
        request (review F5)."""
        data = rows()
        data[0]['comments'] = [comment('c%04d' % n, 'body %d' % n) for n in range(501)]
        save_cp(data, 'cpB')
        run = lambda argv: '\n'.join(json.dumps(row) for row in data)
        latest = json.loads(b.execute(Path('.'), Path('.'), PROJECT, 'alice/session', 'checkpoint',
                                      [TASK, '--latest'], {}, run))
        self.assertEqual(latest['provenance']['covered'], 501)
        self.assertEqual(latest['provenance']['digests'], b.DIGEST_WINDOW)
        self.assertEqual(latest['provenance']['older'], b.OLDER_MAX)
        self.assertEqual(latest['provenance']['verifiable'], b.DIGEST_WINDOW + b.OLDER_MAX)
        self.assertFalse(latest['provenance']['complete'])
        self.assertIsNone(latest['provenance_digests'])
        self.assertLess(len(json.dumps(latest).encode()), 4096)
        for args in ([TASK, '--latest', '--provenance'], [TASK, '--provenance', '--latest']):
            with self.subTest(args=args):
                detailed = json.loads(b.execute(Path('.'), Path('.'), PROJECT, 'alice/session', 'checkpoint',
                                                args, {}, run))
                self.assertEqual(len(detailed['provenance_digests']['digests']), b.DIGEST_WINDOW)
                self.assertEqual(len(detailed['provenance_digests']['older']), b.OLDER_MAX)
        with self.assertRaises(ValueError):
            b.execute(Path('.'), Path('.'), PROJECT, 'alice/session', 'checkpoint',
                      [TASK, '--latest', '--directions'], {}, run)

    def test_help_and_examples_show_ordinary_recent_review_retrieval(self):
        import work
        history = work.help_payload('history')
        notes = ' '.join(history['notes'])
        self.assertIn('history TASK --recent 10', notes)
        self.assertIn('--since-checkpoint', notes)
        self.assertIn('NEWEST VALID CHECKPOINT, BY ANYONE', notes)
        self.assertIn('1..20', history['limits']['recent/last'])
        self.assertIn('1..20', notes)
        self.assertIn('unverified_entries', notes)
        flags = [option['flag'] for option in history['options']]
        self.assertIn('--recent N / --last N', flags)
        self.assertIn('--since-checkpoint', flags)
        self.assertIn('--since-my-checkpoint', flags)
        self.assertIn('--kind comment|event', flags)
        brief = work.help_payload('brief')
        self.assertIn('--full', [option['flag'] for option in brief['options']])
        self.assertIn('full_context', brief['limits'])
        self.assertIn('show TASK', ' '.join(brief['notes']))
        checkpoint = work.help_payload('checkpoint')
        self.assertIn('--latest', [option['flag'] for option in checkpoint['options']])
        self.assertIn('--latest', checkpoint['usage'])
        self.assertIn('--provenance', checkpoint['usage'])
        self.assertIn('--recent', work.VALUE_OPTIONS)


class ClientBriefingTests(unittest.TestCase):
    def test_cli_routes_brief_history_and_checkpoint_as_endpoint_actions(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'client.json'
            config.write_text('{}', encoding='utf-8')
            for action, suffix in [('brief', ['--json']), ('history', ['--limit', '3']),
                                   ('checkpoint', ['--file', 'checkpoint.json'])]:
                with self.subTest(action=action), patch.object(sys, 'argv',
                        ['client.py', '--config', str(config), '--project', PROJECT,
                         '--actor', 'alice/session', '--', action, TASK, *suffix]), \
                        patch.object(client, 'request', return_value=dict(stdout='', stderr='', returncode=0)) as request:
                    self.assertEqual(client.main(), 0)
                    self.assertEqual(request.call_args.args[3], [TASK, *suffix])
                    self.assertEqual(request.call_args.args[4], action)

    def test_checkpoint_file_is_transported_as_text_not_remote_file_path(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint with spaces.json'
            contents = canonical_bytes(checkpoint(rows())).decode()
            path.write_text(contents, encoding='utf-8')
            wire = json.loads(client._wire(PROJECT, 'alice/session',
                              [TASK, '--file', str(path)], 'checkpoint', None))
            self.assertEqual(wire['args'], [TASK, '@attachment:0'])
            self.assertEqual(wire['attachments']['0'], dict(flag='--file', text=contents))


class IntegrationDisagreementBriefTests(unittest.TestCase):
    """The any-pass-wins disagreement is visible in the compact brief (5bb.52).

    The owner decision on kittrial-5bb.32 keeps any-pass-wins, so a brief that
    reports a `passed` integration fact while the newest matching scope records
    something else must say so, naming both facts and both scopes, in both the
    JSON `warnings` list and the rendered `format_brief` output.
    """

    COMMIT = 'a' * 40

    def _reviewed(self):
        store = NativeStore()
        seeded = scope(source_commit=self.COMMIT)
        store.record(payload('lifecycle-scope', operation='scope-1', scope=seeded))
        store.record(payload('integrated', operation='fact-integrated', scope=seeded))
        store.rows[0]['comments'] = []
        store.rows[0]['assignee'] = 'alice/session'
        add_review(store.rows, contribution(self.COMMIT), 'delivery')
        add_review(store.rows, approval('delivery'), 'approval', 'reviewer')
        return store

    def test_brief_warns_and_renders_the_disagreement(self):
        store = self._reviewed()
        second = scope(source_commit=self.COMMIT, integration_commit='merge-b',
                       release_id='release-2')
        store.record(payload('lifecycle-scope', operation='scope-2', scope=second))
        store.record(payload('integrated', 'failed', 'fact-2', scope=second,
                             evidence=['report:newer-failure']))
        result = b.brief(store.rows, PROJECT, TASK)
        warnings = [line for line in result['warnings']
                    if line.startswith('Integration fact disagreement')]
        self.assertEqual(len(warnings), 1)
        for text in ('merge-a', 'merge-b', 'passed', 'failed'):
            self.assertIn(text, warnings[0])
        self.assertEqual(result['review']['integration']['fact'], 'passed')
        self.assertEqual(result['review']['integration']['newest_fact'], 'failed')
        rendered = b.format_brief(result)
        self.assertIn('Integration fact disagreement', rendered)
        self.assertIn('merge-a', rendered)
        self.assertIn('merge-b', rendered)

    def test_brief_has_no_warning_when_the_facts_agree(self):
        store = self._reviewed()
        result = b.brief(store.rows, PROJECT, TASK)
        self.assertFalse(any(line.startswith('Integration fact disagreement')
                             for line in result['warnings']))
        self.assertNotIn('Integration fact disagreement', b.format_brief(result))


class BriefScoresTests(unittest.TestCase):
    """Slice 2 (plan section 3.4, mutant M7): optional compact brief scores.

    Scores are attached only from a warm snapshot, only for authorized lanes, and are
    dropped first whenever adding them would cross the 6000-byte compact brief bound.
    """

    def _warm_report(self, now=None):
        """A report of two lanes (alice as assignee, bob as reviewer), computed at ``now``: a fixed
        moment by default; a real one for a snapshot that must still be inside the cache's time bucket."""
        import agent_scores
        from datetime import datetime, timezone
        if now is None:
            now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        t0 = '2026-12-03T10:00:00Z'
        c1 = w.PREFIX + json.dumps({
            'schema_version': 1, 'operation': 'contribute', 'operation_id': 'op-1',
            'task': TASK, 'commit': 'a' * 40, 'summary': 'Work',
        }, sort_keys=True, separators=(',', ':'))
        rc1 = w.PREFIX + json.dumps({
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'rc-1',
            'task': TASK, 'previous': 'c1', 'contribution': 'c1', 'summary': 'Fix',
            'items': [{'id': 'i1', 'text': 'Fix one thing', 'severity': 'blocking'}],
        }, sort_keys=True, separators=(',', ':'))
        row = {'id': TASK, 'title': 'Task', 'status': 'in_progress', 'assignee': 'alice/session',
               'created_at': t0, 'comments': [
                   {'id': 'c1', 'author': 'alice/session', 'created_at': t0, 'text': c1},
                   {'id': 'rc1', 'author': 'bob/reviewer', 'created_at': '2026-12-03T10:15:00Z', 'text': rc1},
               ]}
        return agent_scores.compute_scores([row], now=now, days=30)

    def _task_with_open_request(self):
        data = rows()
        data[0]['assignee'] = 'alice/session'
        add_review(data, contribution('a' * 40), 'delivery', 'alice/session')
        add_review(data, {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'rc-open-1',
            'task': TASK, 'previous': 'delivery', 'contribution': 'delivery', 'summary': 'Needs fix',
            'items': [{'id': 'i1', 'text': 'Fix', 'severity': 'blocking'}],
        }, 'req1', 'bob/reviewer')
        return data

    def test_warm_and_cold_brief_scores_respect_scope_and_render(self):
        data = self._task_with_open_request()
        warm = self._warm_report()

        # Operator (scope='all') with a warm report gets both assignee and reviewer compact summaries.
        op = b.brief(data, PROJECT, TASK, actor='coord/session', warm_scores=warm, score_scope='all')
        self.assertEqual(op['score_state'], 'warm')
        self.assertEqual(op['assignee_score']['tasks_approved'], 0)
        self.assertEqual(op['assignee_score']['honest_claims'], 'unassessed')
        self.assertEqual(op['reviewer_score']['honest_claims'], 'unassessed')
        rendered = b.format_brief(op)
        self.assertIn('Assignee score:', rendered)
        self.assertIn('Reviewer score:', rendered)

        # Cold: authorized caller sees assignee_score=None and score_state='cold', never a fallback export.
        cold = b.brief(data, PROJECT, TASK, actor='coord/session', warm_scores=None, score_scope='all')
        self.assertEqual(cold['score_state'], 'cold')
        self.assertIsNone(cold['assignee_score'])
        self.assertNotIn('reviewer_score', cold)

        # Own scope (M7 privacy half): alice sees her own assignee_score and NOT bob's reviewer_score.
        own_alice = b.brief(data, PROJECT, TASK, actor='alice/session', warm_scores=warm, score_scope='own')
        self.assertEqual(own_alice['score_state'], 'warm')
        self.assertIn('assignee_score', own_alice)
        self.assertNotIn('reviewer_score', own_alice)
        # Bob (the reviewer) sees his own reviewer_score and NOT alice's assignee_score.
        own_bob = b.brief(data, PROJECT, TASK, actor='bob/reviewer', warm_scores=warm, score_scope='own')
        self.assertEqual(own_bob['score_state'], 'warm')
        self.assertNotIn('assignee_score', own_bob)
        self.assertIn('reviewer_score', own_bob)
        # An unrelated third party sees neither key nor score_state.
        other = b.brief(data, PROJECT, TASK, actor='carol/session', warm_scores=warm, score_scope='own')
        for key in ('assignee_score', 'reviewer_score', 'score_state'):
            self.assertNotIn(key, other)

        # Reviewer identical to assignee is never duplicated under reviewer_score.
        same = b.attach_brief_scores({'task': {'id': TASK}}, warm_scores=warm, scope='all',
                                     assignee='alice/session', reviewer='alice/session', full=True)
        self.assertIn('assignee_score', same)
        self.assertNotIn('reviewer_score', same)

    def test_the_warm_snapshot_is_read_lazily_and_a_lane_without_a_row_is_answered_null(self):
        data = self._task_with_open_request()
        warm = self._warm_report()
        reads = []

        def loader():
            reads.append(1)
            return warm
        # A caller that may see neither lane never reads the snapshot.
        other = b.brief(data, PROJECT, TASK, actor='carol/session', warm_scores=loader, score_scope='own')
        self.assertEqual([], reads)
        for key in ('assignee_score', 'reviewer_score', 'score_state'):
            self.assertNotIn(key, other)
        # An authorized caller reads it exactly once, for both blocks.
        op = b.brief(data, PROJECT, TASK, actor='coord/session', warm_scores=loader, score_scope='all')
        self.assertEqual([1], reads)
        self.assertEqual('warm', op['score_state'])
        self.assertIn('assignee_score', op)
        self.assertIn('reviewer_score', op)
        # Warm, but no row for the lane: the lane has no scored activity, said as null, not as cold.
        quiet = list(data)
        quiet[0] = dict(data[0], assignee='dora/session')
        dora = b.brief(quiet, PROJECT, TASK, actor='dora/session', warm_scores=warm, score_scope='own')
        self.assertEqual('warm', dora['score_state'])
        self.assertIsNone(dora['assignee_score'])
        self.assertNotIn('Assignee score', b.format_brief(dora))
        self.assertNotIn('Reviewer score', b.format_brief(dora))

    def test_the_json_only_cap_drops_the_blocks_without_rendering(self):
        # render=False is the web envelope's rule: the JSON alone is measured, in the same drop order.
        base = {'task': {'id': TASK}}
        warm = self._warm_report()
        base_json = len(json.dumps(base, ensure_ascii=False).encode())
        kept = dict(base)
        b.attach_brief_scores(kept, warm_scores=warm, scope='all', assignee='alice/session',
                              reviewer='bob/reviewer', size_cap=base_json + 100000, render=False)
        self.assertIn('assignee_score', kept)
        self.assertIn('reviewer_score', kept)
        both = len(json.dumps(kept, ensure_ascii=False).encode())
        reviewer_first = dict(base)
        b.attach_brief_scores(reviewer_first, warm_scores=warm, scope='all', assignee='alice/session',
                              reviewer='bob/reviewer', size_cap=both, render=False)
        self.assertIn('assignee_score', reviewer_first)
        self.assertNotIn('reviewer_score', reviewer_first)
        dropped = dict(base)
        b.attach_brief_scores(dropped, warm_scores=warm, scope='all', assignee='alice/session',
                              reviewer='bob/reviewer', size_cap=base_json + 50, render=False)
        self.assertEqual(['score_state', 'task'], sorted(dropped))   # the state is the last to go
        nothing = dict(base)
        b.attach_brief_scores(nothing, warm_scores=warm, scope='all', assignee='alice/session',
                              reviewer='bob/reviewer', size_cap=base_json + 10, render=False)
        self.assertEqual(['task'], sorted(nothing))

    def test_brief_scores_are_dropped_first_when_near_the_6000_byte_bound_kills_m7(self):
        data = self._task_with_open_request()
        warm = self._warm_report()
        base = b.brief(data, PROJECT, TASK)
        base_json = len((json.dumps(base, ensure_ascii=False, indent=2) + '\n').encode())
        # Tight cap that fits base + one score block (~300 B indented) but not both (~600 B):
        # reviewer_score is dropped first and assignee_score is kept.
        one_fits = dict(base)
        b.attach_brief_scores(one_fits, warm_scores=warm, scope='all',
                              assignee='alice/session', reviewer='bob/reviewer',
                              size_cap=base_json + 420)
        self.assertIn('assignee_score', one_fits)
        self.assertNotIn('reviewer_score', one_fits)
        self.assertLess(len((json.dumps(one_fits, ensure_ascii=False, indent=2) + '\n').encode()), base_json + 420)
        # Tighter cap where neither fits: both are dropped cleanly.
        none_fits = dict(base)
        b.attach_brief_scores(none_fits, warm_scores=warm, scope='all',
                              assignee='alice/session', reviewer='bob/reviewer',
                              size_cap=base_json + 50)
        self.assertNotIn('assignee_score', none_fits)
        self.assertNotIn('reviewer_score', none_fits)
        # --full bypasses the compact cap.
        full_res = dict(base)
        b.attach_brief_scores(full_res, warm_scores=warm, scope='all',
                              assignee='alice/session', reviewer='bob/reviewer',
                              size_cap=base_json + 50, full=True)
        self.assertIn('assignee_score', full_res)
        self.assertIn('reviewer_score', full_res)

        # 30-contribution chain with a warm report stays strictly below BRIEF_SCORE_SIZE_CAP (6000 B).
        chain = rows()
        chain[0]['assignee'] = 'alice/session'
        prev = None
        for i in range(30):
            cid = 'c%02d' % i
            p = contribution('%040x' % (i + 1))
            p['operation_id'] = 'op-chain-%02d' % i
            p['summary'] = 'S' * 400
            if prev:
                p['previous'] = prev
                p['supersedes'] = prev
            add_review(chain, p, cid, 'alice/session')
            prev = cid
        bounded = b.brief(chain, PROJECT, TASK, actor='coord/session', warm_scores=warm, score_scope='all')
        self.assertLess(len(json.dumps(bounded, ensure_ascii=False).encode()), b.BRIEF_SCORE_SIZE_CAP)
        self.assertLess(len(b.format_brief(bounded).encode()), b.BRIEF_SCORE_SIZE_CAP)

    def test_execute_brief_never_writes_or_exports_when_cache_is_cold(self):
        """M7 cold-export kill on the CLI/endpoint brief path."""
        import agent_scores
        data = self._task_with_open_request()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / 'projects' / PROJECT
            (project_dir / '.beads').mkdir(parents=True)
            (project_dir / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            run = lambda argv: '\n'.join(json.dumps(row) for row in data)
            with patch.object(agent_scores, 'cached_project_scores',
                              side_effect=AssertionError('brief must never warm the cache')), \
                 patch.object(agent_scores, 'compute_scores',
                              side_effect=AssertionError('brief must never recompute scores')):
                out = json.loads(b.execute(root, project_dir, PROJECT, 'coord-1', 'brief',
                                           [TASK, '--json'], {}, run, operators=['coord-1']))
            self.assertEqual(out['score_state'], 'cold')
            self.assertIsNone(out['assignee_score'])
            self.assertFalse((project_dir / '.read-cache' / agent_scores.CACHE_FILE).exists())
            # A non-operator who is neither assignee nor reviewer gets none of the score keys.
            other = json.loads(b.execute(root, project_dir, PROJECT, 'carol', 'brief',
                                         [TASK, '--json'], {}, run, operators=['coord-1']))
            for key in ('assignee_score', 'reviewer_score', 'score_state'):
                self.assertNotIn(key, other)

    @unittest.skipIf(not __import__('read_cache')._dir_fds(), 'the scores cache needs directory descriptors')
    def test_execute_brief_takes_the_transports_scope_and_holds_a_library_caller_to_the_operator_rule(self):
        """The transport (endpoint.py) hands the brief its lanes scope, plan 5.1; a library caller that
        names none, or a nonsense word, is held to the kit's one operator rule, which is never wider."""
        import agent_scores
        import read_cache
        data = self._task_with_open_request()
        warm = self._warm_report()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / 'projects' / PROJECT
            (project_dir / '.beads').mkdir(parents=True)
            (project_dir / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            run = lambda argv: '\n'.join(json.dumps(row) for row in data)

            def brief(actor, operators, **scope):
                out = json.loads(b.execute(root, project_dir, PROJECT, actor, 'brief', [TASK, '--json'], {}, run,
                                           operators=operators, **scope))
                return {key: out.get(key, 'absent') for key in ('assignee_score', 'reviewer_score', 'score_state')}

            nothing = {'assignee_score': 'absent', 'reviewer_score': 'absent', 'score_state': 'absent'}
            # Cold. The transport's word is honoured both ways: 'all' for an actor the operator list
            # does not name, and 'own' for a listed operator who holds neither lane.
            self.assertEqual({'assignee_score': None, 'reviewer_score': 'absent', 'score_state': 'cold'},
                             brief('somebody', ['nobody'], score_scope='all'))
            self.assertEqual(nothing, brief('coord-1', ['coord-1'], score_scope='own'))
            # No word, or a nonsense one: the operator rule alone.
            self.assertEqual(nothing, brief('somebody', ['nobody']))
            self.assertEqual('cold', brief('coord-1', ['coord-1'])['score_state'])
            self.assertEqual(nothing, brief('somebody', ['nobody'], score_scope='everything'))

            # Warm: the transport's 'all' shows both lanes; 'own' shows a caller only their own lane.
            # The snapshot is one a scores read would leave NOW (inside the cache's time bucket: a
            # brief is served only what the scores route itself would still serve), for the
            # tracker's current generation and under no authority context, which is what this
            # brief, given no context, asks for.
            from datetime import datetime, timezone
            cache = project_dir / read_cache.CACHE_DIR
            cache.mkdir(parents=True)
            fresh = self._warm_report(now=datetime.now(timezone.utc))
            (cache / agent_scores.CACHE_FILE).write_bytes(agent_scores._cache_bytes(fresh, 'a' * 32, 30))
            with patch.object(read_cache, 'project_generation', return_value='a' * 32):
                shown = lambda out: tuple(out[key] != 'absent' for key in ('assignee_score', 'reviewer_score'))
                both = brief('somebody', ['nobody'], score_scope='all')
                self.assertEqual(('warm', (True, True)), (both['score_state'], shown(both)))
                alice = brief('alice/session', ['nobody'], score_scope='own')
                self.assertEqual(('warm', (True, False)), (alice['score_state'], shown(alice)))
                self.assertEqual(('warm', (False, True)),
                                 (lambda bob: (bob['score_state'], shown(bob)))(brief('bob/reviewer', ['nobody'], score_scope='own')))
                self.assertEqual(nothing, brief('somebody', ['nobody'], score_scope='own'))

    @unittest.skipIf(not __import__('read_cache')._dir_fds(), 'the scores cache needs directory descriptors')
    def test_no_scores_reads_no_snapshot_and_names_no_lane_even_when_warm(self):
        """``brief TASK --no-scores``: the HTTP service reads its briefs with it and attaches the block
        itself, once, under its own caller's live rule; so this brief reads no snapshot, asks for no
        context and names no lane, warm or not."""
        import agent_scores
        import read_cache
        data = self._task_with_open_request()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / 'projects' / PROJECT
            (project_dir / '.beads').mkdir(parents=True)
            (project_dir / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            run = lambda argv: '\n'.join(json.dumps(row) for row in data)
            from datetime import datetime, timezone
            cache = project_dir / read_cache.CACHE_DIR
            cache.mkdir(parents=True)
            # A snapshot a brief COULD serve: computed now, for this generation, under the authority
            # context the brief below names.
            state = {'agents': {}}
            (cache / agent_scores.CACHE_FILE).write_bytes(agent_scores._cache_bytes(
                self._warm_report(now=datetime.now(timezone.utc)), 'a' * 32, 30,
                context=agent_scores._context_key(state, None, None, PROJECT)))
            asked = []
            state = {'agents': {}}
            context = lambda: asked.append('context') or {'authority_state': state}
            with patch.object(read_cache, 'project_generation', return_value='a' * 32), \
                    patch.object(agent_scores, 'read_warm_project_scores',
                                 side_effect=AssertionError('--no-scores reads no snapshot')):
                for actor in ('coord-1', 'alice/session', 'bob/reviewer', 'carol'):
                    with self.subTest(actor=actor):
                        out = json.loads(b.execute(root, project_dir, PROJECT, actor, 'brief',
                                                   [TASK, '--json', '--no-scores'], {}, run,
                                                   operators=['coord-1'], score_context=context))
                        for key in ('assignee_score', 'reviewer_score', 'score_state'):
                            self.assertNotIn(key, out)
            # The same brief without the flag reads the snapshot once: the flag is what turned it away.
            with patch.object(read_cache, 'project_generation', return_value='a' * 32), \
                    patch.object(agent_scores, 'read_warm_project_scores',
                                 wraps=agent_scores.read_warm_project_scores) as read:
                plain = json.loads(b.execute(root, project_dir, PROJECT, 'coord-1', 'brief', [TASK, '--json'], {},
                                             run, operators=['coord-1'], score_context=context))
            self.assertEqual('warm', plain['score_state'])
            self.assertEqual(1, read.call_count)
            self.assertEqual(['context'], asked)

    def test_unpinned_cache_directory_answers_cold_everywhere(self):
        """Coordinator ruling 01a26eb0 (Option A): where directories cannot be pinned (Windows,
        ``read_cache.pin_cache_directory`` -> ``(None, 'unsupported')``), both the scores read and
        the brief answer cold with correct cold values and no export beyond the cold path."""
        import agent_scores
        import read_cache
        data = self._task_with_open_request()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / PROJECT
            project_dir.mkdir()
            exports = []
            def run(cmd):
                if cmd and cmd[0] == 'export':
                    exports.append(list(cmd))
                return '\n'.join(json.dumps(r) for r in data) + '\n'
            with patch.object(read_cache, 'pin_cache_directory', return_value=(None, 'unsupported')), \
                    patch.object(read_cache, 'project_generation', return_value='a' * 32):
                scores = agent_scores.cached_project_scores(root, project_dir, run, days=30)
                self.assertFalse(scores['coverage']['cache_hit'])
                self.assertEqual(1, len(exports))
                self.assertIsNone(agent_scores.read_warm_project_scores(root, project_dir, days=30))
                self.assertEqual(1, len(exports))
                out = json.loads(b.execute(root, project_dir, PROJECT, 'coord-1', 'brief',
                                           [TASK, '--json'], {}, run, operators=['coord-1']))
                self.assertEqual('cold', out['score_state'])
                self.assertIsNone(out.get('assignee_score'))
                self.assertIsNone(out.get('reviewer_score'))
                # Brief itself runs one export for the task rows; the warm-score check runs none.
                self.assertEqual(2, len(exports))

    def test_the_context_is_asked_once_only_for_a_caller_who_may_see_a_lane_and_binds_the_snapshot(self):
        """``score_context`` gives the brief the fold's non-tracker inputs; the warm read is asked for
        them, once, and only for a caller who may see some lane (a caller who may see neither costs no
        read and no context). A snapshot judged under another context is cold, as the scores route
        would find it."""
        import agent_scores
        data = self._task_with_open_request()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / 'projects' / PROJECT
            (project_dir / '.beads').mkdir(parents=True)
            (project_dir / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            run = lambda argv: '\n'.join(json.dumps(row) for row in data)
            context = {'authority_state': {'agents': {'a1': {}}}, 'nudges': [], 'coordinators': ()}
            for actor, scope, expected in (('carol', 'own', 0), ('coord-1', 'own', 0),
                                           ('alice/session', 'own', 1), ('somebody', 'all', 1)):
                with self.subTest(actor=actor, scope=scope):
                    asked = []
                    reads = []

                    def give():
                        asked.append(1)
                        return dict(context)

                    def read(root_, path_, **kwargs):
                        reads.append(kwargs)
                        return None
                    with patch.object(agent_scores, 'read_warm_project_scores', side_effect=read):
                        json.loads(b.execute(root, project_dir, PROJECT, actor, 'brief', [TASK, '--json'], {},
                                             run, operators=['nobody'], score_scope=scope, score_context=give))
                    self.assertEqual([1] * expected, asked)
                    self.assertEqual(expected, len(reads))
                    for kwargs in reads:
                        self.assertEqual({'days': 30, **context}, kwargs)

    def test_lane_scoreable_is_the_one_authorization_the_attach_uses(self):
        self.assertTrue(b.lane_scoreable('alice/session', 'all'))
        self.assertTrue(b.lane_scoreable('alice/session', 'own', {'alice'}))
        self.assertTrue(b.lane_scoreable('Team/Bob', 'own', {'team'}))
        self.assertFalse(b.lane_scoreable('alice/session', 'own', {'bob'}))
        self.assertFalse(b.lane_scoreable('alice/session', 'none', {'alice'}))
        self.assertFalse(b.lane_scoreable(None, 'all'))
        self.assertFalse(b.lane_scoreable('  ', 'all'))
        self.assertFalse(b.lane_scoreable('alice/session', 'own'))
        self.assertFalse(b.lane_scoreable('alice/session', None, {'alice'}))



if __name__ == '__main__':
    unittest.main()


class HistoryContractDocsTests(unittest.TestCase):
    def test_cli_contract_says_the_ten_keys_are_on_every_history_answer(self):
        """G3: the additive keys are on every answer, not only a checkpoint-relative one."""
        text = (Path(__file__).resolve().parents[1] / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8')
        section = text.split('### `history`: additive keys', 1)[1].split('\n### ', 1)[0]
        self.assertIn('ten keys to **every** history answer', section)
        self.assertNotIn('A checkpoint-relative read also carries', section)
        for key in ('order', 'kind', 'since_checkpoint', 'snapshot_entries', 'omitted_entries',
                    'checkpoint_author', 'checkpoint_timestamp', 'checkpoint_coverage',
                    'unverified_entries', 'checkpoint_note'):
            self.assertIn('`%s`' % key, section)
        self.assertIn('`total_entries`', section)
        self.assertIn('plain read the checkpoint keys are `null`', section)
