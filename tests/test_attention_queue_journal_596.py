"""kittrial-5bb.596 r4 M2: the light queue applies the same handoff-journal error override as work.queue.

A malformed .handoff-requests/*.json journal makes every row review_state='error', claimable=False
on both the normal queue and the attention_queue (direct) path.
"""
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import work  # noqa: E402
from test_briefing import rows  # noqa: E402


class AttentionQueueJournalTests(unittest.TestCase):
    def test_a_malformed_journal_gives_the_same_state_and_claimable_on_both_paths(self):
        data = rows()
        data[0].update(status='open', assignee=None)
        with tempfile.TemporaryDirectory() as temp:
            journal = Path(temp) / 'requests'
            journal.mkdir()
            (journal / 'corrupt.json').write_text('{not json', encoding='utf-8')
            normal = work.queue(data, 'alice/session', [], request_dir=journal)
            light = work.queue(data, 'alice/session', [], request_dir=journal, attention_bound=1000)
        normal_item = normal['items'][0]
        light_item = light['items'][0]
        self.assertEqual(('error', False, 'error', 'operator'),
                         (normal_item['review_state'], normal_item['claimable'],
                          normal_item['work_state'], normal_item['next_actor']))
        self.assertIs(False, normal_item['claimable'])
        self.assertEqual(
            (normal_item['review_state'], normal_item['claimable']),
            (light_item['review_state'], light_item['claimable']))
        self.assertEqual('error', light_item['review_state'])
        self.assertIs(False, light_item['claimable'])

    def test_a_clean_project_reads_none_and_claimable_on_the_light_path(self):
        data = rows()
        data[0].update(status='open', assignee=None)
        with tempfile.TemporaryDirectory() as temp:
            journal = Path(temp) / 'requests'
            journal.mkdir()
            light = work.queue(data, 'alice/session', [], request_dir=journal, attention_bound=1000)
        item = light['items'][0]
        self.assertEqual('none', item['review_state'])
        self.assertIs(True, item['claimable'])


if __name__ == '__main__':
    unittest.main()
