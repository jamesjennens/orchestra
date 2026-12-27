"""Gap tests closing baseline mutation survivors in merge_gate.py."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
TESTS = KIT / 'tests'
for entry in (str(KIT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import k750_support as k  # noqa: E402
import merge_gate  # noqa: E402
import review_workflow  # noqa: E402


class MergeGateGapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / 'proj-a'
        self.project.mkdir()

    def test_brief_carries_and_block_approves_require_explicit_null_refusal_and_canonical_head(self):
        commit = 'a' * 40
        self.assertFalse(merge_gate.brief_carries({'approved_head': commit}))
        self.assertTrue(merge_gate.brief_carries({'approved_head': commit, 'refusal': None}))
        self.assertFalse(merge_gate.block_approves({'approved_head': commit.upper(), 'refusal': None}, commit))
        self.assertTrue(merge_gate.block_approves({'approved_head': commit, 'refusal': None}, commit.upper()))

    def test_setting_classify_and_write_enforce_strict_types_and_valid_routes(self):
        bad_schema = json.dumps({
            'schema_version': True,
            'premerge_requires_head': False,
            'set_by': 'op-1',
            'set_at': '2026-12-23T00:00:00Z',
            'set_via': 'host',
            'previous': None,
        }).encode('utf-8')
        record, why = merge_gate.classify(bad_schema)
        self.assertIsNone(record)
        self.assertTrue(why)
        good, _ = merge_gate.classify(bad_schema.replace(b'"schema_version": true', b'"schema_version": 1'))
        self.assertIsNotNone(good)

        with self.assertRaises(ValueError):
            merge_gate.write(self.project, 1, 'op-1', 'host', at='2026-12-23T00:00:00Z')
        with self.assertRaises(ValueError):
            merge_gate.write(self.project, True, 'op-1', 'cli', at='2026-12-23T00:00:00Z')
        self.assertFalse(merge_gate.setting_path(self.project).exists())

    def test_is_marked_respects_explicit_non_marked_code_and_read_block_without_journal_defaults_off(self):
        untagged_hold = review_workflow.MergeHoldRefusal('held')
        self.assertTrue(merge_gate.is_marked(untagged_hold))
        tagged_non_marked = review_workflow.MergeHoldRefusal('rule')
        tagged_non_marked.merge_gate_code = merge_gate.INSTALLATION_RULE
        self.assertFalse(merge_gate.is_marked(tagged_non_marked))

        review = k.Review()
        contrib = review.contribute(k.COMMIT_1)
        review.approve(contrib)
        block = merge_gate.read_block(review.issue, [k.OPERATOR], None)
        self.assertIs(False, block['premerge_requires_head'])
        self.assertEqual(k.COMMIT_1, block['approved_head'])


if __name__ == '__main__':
    unittest.main()
