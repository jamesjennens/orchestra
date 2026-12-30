"""A partial or serial load must not pass as a successful task page timing."""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tools/slow_pages/task_timing.py'


class TimingTests(unittest.TestCase):
    def test_generator_has_all_families_and_bound_corrections(self):
        script = ROOT / 'tools/slow_pages/task_records.py'
        self.assertTrue(script.is_file())
        from tools.slow_pages import task_records
        from collections import Counter
        for factor in (1, 2):
            records = list(task_records.catalogs(factor))
            self.assertEqual(Counter(r['labels'][0] for r in records),
                             dict.fromkeys(('proposal', 'capability', 'requirement', 'reference'), 75 * factor))
            self.assertTrue(all(len(r['comments']) == 10 for r in records))
            average = sum(len(c['text']) for r in records for c in r['comments']) / (10 * len(records))
            self.assertTrue(1900 < average < 2100, average)
            evidence = list(task_records.integrations(factor))
            self.assertEqual(len(evidence), 2000 * factor)
            self.assertEqual(sum(bool(entry) for _, _, entry in evidence), 20 * factor)

    def test_only_complete_successful_parallel_samples_count(self):
        self.assertTrue(SCRIPT.is_file(), 'no timing validator')
        spec = importlib.util.spec_from_file_location('task_timing', SCRIPT)
        timing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(timing)
        def call(name, start, end):
            return dict(name=name, start=start, first=end-1, end=end, bytes=10, status=200)
        calls = [call('orch00', 0, 9), call('brief', 0, 50), call('history', 1, 80),
                 call('files', 51, 70), call('lifecycle', 52, 90)]
        sample = dict(calls=calls, useful=60, activity=85, complete=100)
        timing.validate(sample)
        for changed in (calls[:-1], calls + [call('brief', 50, 74)],
                        calls[:2] + [call('history', 51, 80)] + calls[3:],
                        calls[:-1] + [dict(calls[-1], status=503)]):
            with self.assertRaises(ValueError):
                timing.validate(dict(sample, calls=changed))
        with self.assertRaises(ValueError):
            timing.validate(dict(sample, complete=85))
