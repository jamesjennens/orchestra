"""Gap tests closing baseline mutation survivors in reserved_comments.py."""
import json
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

from export_requirements import ACCEPTANCE_PREFIX  # noqa: E402
from requirements import canonical_bytes, content_hash  # noqa: E402
import reserved_comments as rc  # noqa: E402


class ReservedCommentsGapTests(unittest.TestCase):
    def _signed_acceptance(self, record):
        rec = dict(record)
        rec.pop('sha256', None)
        rec['sha256'] = content_hash(rec)
        return ACCEPTANCE_PREFIX + canonical_bytes(rec).decode('utf-8')

    def test_parse_acceptance_record_enforces_int_revision_paired_digest_and_no_apply_evidence(self):
        decision = {
            'decision_id': 'dec-1',
            'owners': ['owner-a'],
            'approvers': ['owner-a'],
            'policy': 'any-owner',
            'evidence': 'review-1',
        }
        apply_rec = {
            'schema_version': 1,
            'source': 'requirement-apply',
            'id': 'proj-1',
            'revision': 1,
            'record_sha256': 'd' * 64,
            'acceptance_state': 'accepted',
            'decision': decision,
            'evidence': None,
            'operator': 'op-1',
            'at': '2026-10-20T00:00:00Z',
        }
        self.assertIsNotNone(rc.parse_acceptance_record(self._signed_acceptance(apply_rec)))

        bool_rev = dict(apply_rec, revision=True)
        self.assertIsNone(rc.parse_acceptance_record(self._signed_acceptance(bool_rev)))

        apply_with_evidence = dict(apply_rec, evidence='extra-evidence')
        self.assertIsNone(rc.parse_acceptance_record(self._signed_acceptance(apply_with_evidence)))

        backfill = {
            'schema_version': 1,
            'source': 'requirement-backfill',
            'id': 'proj-1',
            'revision': None,
            'record_sha256': None,
            'acceptance_state': 'accepted',
            'decision': None,
            'evidence': 'backfill-1',
            'operator': 'op-1',
            'at': '2026-10-20T00:00:00Z',
        }
        self.assertIsNotNone(rc.parse_acceptance_record(self._signed_acceptance(backfill)))
        self.assertIsNone(rc.parse_acceptance_record(self._signed_acceptance(dict(backfill, revision=1))))
        self.assertIsNone(rc.parse_acceptance_record(self._signed_acceptance(dict(backfill, record_sha256='e' * 64))))

    def test_handoff_operator_requires_from_actor_and_http_actor_like_catches_nfkc_confusables(self):
        identity = {
            'operator': True,
            'payload': {
                'task': 'proj-1',
                'from_actor': 'actor-a',
                'to_actor': 'actor-b',
            },
        }
        self.assertTrue(rc.handoff_context_ok(identity, 'actor-a', 'proj-1'))
        self.assertFalse(rc.handoff_context_ok(identity, 'actor-b', 'proj-1'))

        fullwidth_usr = '\uff55\uff53\uff52_0123456789abcdef'
        fullwidth_agent = '\uff41\uff47\uff45\uff4e\uff54_0123456789abcdef'
        self.assertTrue(rc.http_actor_like(fullwidth_usr))
        self.assertTrue(rc.http_actor_like(fullwidth_agent))
        self.assertFalse(rc.http_actor_like('actor-a'))

    def test_dep_file_edge_parser_accepts_exact_thousand_edges_and_rejects_one_more(self):
        line = json.dumps({'from': 'proj-1', 'to': 'proj-2'})
        exact_text = '\n'.join([line] * rc.EDGE_LINES_MAX)
        ok = rc.write_targets(['dep', 'add', '@attachment:0'], {'0': {'flag': '--file', 'text': exact_text}})
        self.assertIsNone(ok['refusal'])
        self.assertEqual(['proj-1', 'proj-2'], ok['targets'])

        over_text = '\n'.join([line] * (rc.EDGE_LINES_MAX + 1))
        over = rc.write_targets(['dep', 'add', '@attachment:0'], {'0': {'flag': '--file', 'text': over_text}})
        self.assertIsNotNone(over['refusal'])


if __name__ == '__main__':
    unittest.main()
