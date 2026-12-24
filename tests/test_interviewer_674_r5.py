"""kittrial-5bb.674 S3 r5: request-changes 01a26f83 (codexrev review-k674r4-codexrev.md).

R4-01: an interviewer agent created with a model keeps it, as an ordinary agent does: the returned and stored model,
model_first_seen_at at its creation, and one history entry, next to its null credential.
"""
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import test_interviewer_674 as part1  # noqa: E402


class InterviewerModelTests(part1.InterviewerCase):
    def test_an_interviewer_created_with_a_model_keeps_it_from_its_creation(self):
        answer = self.interviewer(model='claude-opus-5-5', tool='claude-code')
        self.assertEqual(201, answer.status, answer.data)
        self.assertIsNone(answer.data['credential'])
        self.assertEqual('claude-opus-5-5', answer.data['agent'].get('model'))
        record = self.service.state['agents'][answer.data['agent']['id']]
        self.assertEqual('claude-opus-5-5', record.get('model'))
        self.assertEqual(record['created_at'], record.get('model_first_seen_at'))
        history = record.get('model_history') or []
        self.assertEqual(1, len(history), history)
        self.assertEqual(('claude-opus-5-5', record['created_at']),
                         (history[0].get('model'), history[0].get('first_seen_at')))

    def test_an_interviewer_created_without_a_model_has_the_ordinary_empty_fields(self):
        answer = self.interviewer()
        self.assertEqual(201, answer.status, answer.data)
        record = self.service.state['agents'][answer.data['agent']['id']]
        ordinary = self.request('POST', '/v1/agents', {'name': 'Plain'}, token=self.tokens['carl'])
        self.assertEqual(201, ordinary.status, ordinary.data)
        plain = self.service.state['agents'][ordinary.data['agent']['id']]
        for field in ('model', 'model_first_seen_at', 'model_history'):
            self.assertIn(field, record, field)
            self.assertEqual(plain[field], record[field], field)


if __name__ == '__main__':
    unittest.main()
