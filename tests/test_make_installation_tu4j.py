"""tools/slow_pages/make_installation.py: commits in the past and record entries (kittrial-tu4j)."""
import json
import random
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.slow_pages import make_installation as generator  # noqa: E402


class TwoMoreNumbers(unittest.TestCase):
    def test_the_help_says_what_a_project_for_measuring_needs(self):
        text = ' '.join(generator.arguments().format_help().split())
        self.assertIn('A project for measuring speed needs all three, tasks, a long past and a few hundred record '
                      'entries; a small young one shows nothing.', text)
        args = generator.arguments().parse_args(['x', '--factor', '1', '--commits', '5000', '--record-entries', '300'])
        self.assertEqual((5000, 300), (args.commits, args.record_entries))
        self.assertEqual((0, 0), (lambda a: (a.commits, a.record_entries))(
            generator.arguments().parse_args(['x', '--factor', '1'])))

    def test_record_entries_carry_their_time_in_ids_of_version_7(self):
        rows = list(generator.record_entries('orch00', 300, random.Random(1)))
        self.assertEqual(300, len(rows))
        self.assertEqual(300, len({r[0] for r in rows}))
        for eid, task, kind, _, _, value, created in rows:
            self.assertEqual('7', eid[14])
            ms = int(eid[:8] + eid[9:13], 16)
            when = datetime.fromtimestamp(ms / 1000, timezone.utc).replace(tzinfo=None)
            self.assertEqual(created, generator.stamp(when))
            self.assertTrue(task.startswith('orch00-t'))
            self.assertEqual(1, len(json.loads(value)))
        named = [next(iter(json.loads(r[5]))) for r in rows]
        self.assertEqual({'title', 'description', 'acceptance_criteria', 'status'}, set(named))
        self.assertEqual(len(generator.COLUMNS['events'].split()), len(rows[0]))

    def test_the_past_is_made_in_one_client(self):
        sql = generator.empty_commits('orch00', 5000)
        self.assertTrue(sql.startswith('USE `orch00`;\n'))
        self.assertEqual(5000, sql.count("CALL DOLT_COMMIT('--allow-empty'"))


if __name__ == '__main__':
    unittest.main()
