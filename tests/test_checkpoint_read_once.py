"""One read hashes each entry once and looks for the lane-state records once (kittrial-35rd, step 1).

``FrozenAnswers`` and the tests whose text begins with "Comparison" are COMPARISONS: they hold that no answer
changes. Every other test here fails without the change it names.
"""
from collections import Counter
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checkpoint_histories as h
import briefing as b
import lane_state
from requirements import content_hash

FROZEN = Path(__file__).resolve().parent / 'fixtures' / 'checkpoint_answers_4e9c3a30.json'


def long_history(**options):
    return h.History(count=12, **options).row()


class FrozenAnswers(unittest.TestCase):
    """Comparison: every read's answer, field by field, is the one the kit gave before the change."""

    @classmethod
    def setUpClass(cls):
        cls.frozen = json.loads(FROZEN.read_text(encoding='utf-8'))
        cls.histories = dict(h.histories())

    def compare(self, part, parts):
        names = list(self.histories)
        self.assertEqual(names, list(self.frozen['histories']))
        self.assertEqual(list(h.READS), self.frozen['reads'])
        for name in names[part::parts]:
            row, old = self.histories[name], self.frozen['histories'][name]
            with self.subTest(history=name):
                if old is None:
                    self.assertIsNone(row)
                    continue
                self.assertEqual(h.row_digest(row), old['row'], 'the history itself is another one: this compares nothing')
                for read, kept in zip(h.READS, old['answers']):
                    with self.subTest(read=read):
                        self.assertEqual(list(h.answer(read, row).items()), [tuple(self.frozen['fields'][at]) for at in kept])

    def test_every_answer_is_the_frozen_one_first_half(self):
        self.compare(0, 2)

    def test_every_answer_is_the_frozen_one_second_half(self):
        self.compare(1, 2)

    def test_the_frozen_histories_reach_what_they_are_for(self):
        """The 33 histories, each with and without a wait and lane states, 60 random chains; waits open and answered."""
        self.assertEqual(len(h.CASES), 33)
        names = list(self.histories)
        self.assertEqual(sum(name.startswith('random chain') for name in names), 60)
        for variant, _wait, _lane in h.variants():
            self.assertEqual(sum(name.endswith(variant) for name in names),
                             sum(4 if moves else 1 for _name, moves, _damage in h.CASES) + len(h.EXTRA))
        fields = Counter(tuple(field) for field in self.frozen['fields'])
        for wanted in (('.open.0.state', '"waiting-on-coordinator"'), ('.episodes.0.outcome', '"answered"'),
                       ('.newer_activity_coverage', '"windowed"'), ('.newer_activity_coverage', '"timestamp"'),
                       ('.newer_activity_coverage', '"current"'), ('.newer_activity_coverage', '"snapshot"')):
            self.assertIn(wanted, fields)


class OneHashPerRead(unittest.TestCase):
    """A.1: whatever the number of checkpoints, a snapshot's entries are hashed once in a read."""

    def hashes(self, read, row):
        """{entry id: how often its content was hashed} during one read."""
        seen = Counter()

        def counted(value):
            if isinstance(value, dict) and 'entry_id' in value and 'body' in value:
                seen[value['entry_id']] += 1
            return content_hash(value)
        with mock.patch.object(b, 'content_hash', counted):
            h.READS[read](copy.deepcopy(row))
        return seen

    def test_each_read_hashes_each_entry_at_most_once(self):
        row = long_history(lane=True)
        row['comments'].append({'id': 'late', 'author': h.OTHER, 'created_at': '2026-09-02T00:00:00Z', 'text': 'Newer.'})
        for read in h.READS:
            with self.subTest(read=read):
                seen = self.hashes(read, row)
                if read != 'chain':         # that one makes no snapshot
                    self.assertEqual(set(seen), {h.TASK + '-c' + comment['id'] for comment in row['comments']})
                    self.assertEqual({name: count for name, count in seen.items() if count > 1}, {})

    def test_a_holders_question_costs_one_more_snapshot_and_not_one_per_checkpoint(self):
        """The waits of a holder who asks in a comment are read from a snapshot of their own, hashed once as well."""
        row = long_history()
        dict(h.EXTRA)['the holder asks in a comment'](row, None)
        for read in ('waits', 'work', 'work, attention'):
            with self.subTest(read=read):
                self.assertEqual(set(self.hashes(read, row).values()), {2})

    def test_a_resolved_direction_is_checked_without_a_second_hash(self):
        row = long_history()
        [digest] = [value for key, value in b.snapshot([row], h.PROJECT, h.TASK)['entry_digests'].items() if key.endswith('-cnote-0')]
        h.edit(lambda p: p.update(directions=[{'id': h.TASK + '-cnote-0', 'state': 'resolved', 'digest': digest, 'note': 'made up',
                                              'evidence': 'made up'}]))(row, -1)
        self.assertEqual(b.checkpoint_state(row)['invalid'], [])
        for read in ('work row', 'brief', 'directions'):
            with self.subTest(read=read):
                self.assertEqual(max(self.hashes(read, row).values()), 1)


class DigestOfTheRightEntry(unittest.TestCase):
    """The snapshot's digest is used for the snapshot's own entry as it stands, and for nothing else."""

    def setUp(self):
        self.data = b.snapshot([long_history()], h.PROJECT, h.TASK)
        self.known = self.data['entry_digests']
        self.entry = self.data['entries'][3]
        self.recorded = {'digests': {self.entry['entry_id']: content_hash(self.entry)}, 'older': {}}

    def test_its_own_entry_is_answered_without_hashing(self):
        with mock.patch.object(b, 'content_hash', side_effect=AssertionError('hashed again')):
            self.assertEqual(b.classify_entry(self.entry, self.recorded, self.known), 'incorporated')
            cut = b.excluding_checkpoint(self.data, 'cp-5', h.OWNER)
            self.assertEqual(b.classify_entry(self.entry, self.recorded, cut['entry_digests']), 'incorporated')

    def test_an_entry_changed_after_the_snapshot_is_hashed(self):
        self.entry['body'] += ' edited'
        self.assertEqual(b.entry_digest(self.entry, self.known), content_hash(self.entry))
        self.assertEqual(b.classify_entry(self.entry, self.recorded, self.known), 'changed')
        self.entry['revision'] = True
        self.assertEqual(b.entry_digest(self.entry, self.known), content_hash(self.entry))

    def test_an_entry_of_another_snapshot_is_hashed(self):
        other = dict(self.entry, body='The same id, another text.')
        self.assertEqual(b.entry_digest(other, self.known), content_hash(other))
        self.assertEqual(b.classify_entry(other, self.recorded, self.known), 'changed')

    def test_digests_that_were_stored_are_not_believed(self):
        """A snapshot read back from a file holds a plain dict, right or wrong: the entry is hashed."""
        stored = json.loads(json.dumps(self.data))
        self.assertIs(type(stored['entry_digests']), dict)
        stored['entry_digests'] = {key: 'f' * 64 for key in stored['entry_digests']}
        for known in (stored['entry_digests'], None):
            self.assertEqual(b.classify_entry(stored['entries'][3], self.recorded, known), 'incorporated')

    def test_a_copied_snapshot_answers_for_its_copies_only_as_they_stand(self):
        twin = copy.deepcopy(self.data)
        twin['entries'][3]['body'] = 'changed in the copy'
        self.assertEqual(b.entry_digest(twin['entries'][3], twin['entry_digests']), content_hash(twin['entries'][3]))
        self.assertEqual(b.entry_digest(self.entry, self.known), content_hash(self.entry))

    def test_the_written_form_of_a_snapshot_is_unchanged(self):
        """Comparison: cursors and saved snapshots hash the digests as a plain object."""
        plain = dict(self.data, entry_digests=dict(self.known))
        self.assertEqual(content_hash(self.data), content_hash(plain))
        self.assertEqual(json.dumps(self.data), json.dumps(plain))


class LaneStatesOncePerSnapshot(unittest.TestCase):
    """A.2: the records are looked for once per snapshot, not once per checkpoint."""

    def test_one_look_at_each_text_for_all_checkpoints(self):
        row = long_history(lane=True)
        data, state, seen = b.snapshot([row], h.PROJECT, h.TASK), b.checkpoint_state(row), Counter()
        comments = {comment['id']: comment for comment in row['comments']}
        parse = lane_state.parse

        def counted(text):
            seen[text] += 1
            return parse(text)
        with mock.patch.object(lane_state, 'parse', counted):
            for index, (cid, _payload) in enumerate(state['history']):
                b.checkpoint_selection(data, state, index, comments[cid])
        texts = Counter(entry['body'] for entry in data['entries'] if entry['author'] == h.OWNER)
        self.assertEqual({text: count for text, count in seen.items() if count > texts[text]}, {})
        self.assertTrue(seen)

    def test_each_checkpoint_gets_its_own_records_in_any_order_of_asking(self):
        """Comparison: per author and checkpoint the same ids as a look at every entry gives."""
        data = b.snapshot([long_history(lane=True)], h.PROJECT, h.TASK)
        for author in (h.OWNER, h.OTHER, None, h.OWNER):
            for index in reversed(range(13)):
                wanted = {entry['entry_id'] for entry in data['entries'] if b.lane_state_record(
                    {'author': entry['author'], 'text': entry['body']}, 'cp-%d' % index, author)}
                found = b.lane_state_entry_ids(data, 'cp-%d' % index, author)
                self.assertEqual(found, wanted)
                found.add('a caller may do what it likes with its own set')

    def test_a_cut_snapshot_is_looked_at_for_itself(self):
        """Comparison: entries left out of a view are not named from the whole snapshot."""
        data = b.snapshot([long_history(lane=True)], h.PROJECT, h.TASK)
        self.assertEqual(b.lane_state_entry_ids(data, 'cp-4', h.OWNER), {h.TASK + '-cls-4'})
        fewer = dict(data, entries=[entry for entry in data['entries'] if not entry['entry_id'].endswith('-cls-4')])
        self.assertEqual(b.lane_state_entry_ids(fewer, 'cp-4', h.OWNER), set())


if __name__ == '__main__':
    unittest.main()
