"""kittrial-5bb.673 step 3b: the records an interview item becomes, against the real endpoint and bd.

S2's two real-bd tests (tests/test_interview_mode_real_bd.py at cbb3140c), re-pointed at the
seams: the interview is made and finished through ``interview_store`` (as step 3c's confirm will),
and the records go through the real ``EndpointBackend`` and ``endpoint.py``. All three record shapes
(a requirement with its acceptance, a decision through ``room-decision`` with ``source: interview``,
a proposal) open with the fixed ``Source: guest interview (...)`` line, validate with the existing
validators, and ``briefing`` recognises it. ``room-decision`` refuses an unconfirmed binding (G12)
with 409, and a contributor who is not a reader is refused the interview but shown its records.
"""
import json
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import briefing
import interview_store
import proposal_records
import requirement_records as records
import rooms
import test_bd_label_aliases as rb
import test_claim_held as held
import test_http_review_fixes as fixes

DRAFTS = [{'kind': 'requirement', 'title': 'Enforce 16:00 cutoff',
           'text': 'Orders after 16:00 roll to the next business day.', 'point': 'Cutoff'},
          {'kind': 'decision', 'title': 'Use exchange holiday calendar',
           'text': 'Holiday rolls follow the primary exchange calendar.', 'point': 'Holiday'}]


class InterviewItemsRealBdTests(held.Members, fixes.Harness, rb.RealBdLabelAliasTests):
    """The real EndpointBackend, endpoint.py and bd."""

    def make_backend(self):
        return held.http_service.EndpointBackend(
            sys.executable, str(KIT / 'endpoint.py'), str(self.root), service=self.service)

    def setUp(self):
        fixes.Harness.setUp(self)
        admin = self.admin_token()
        registered = self.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'PP'}, token=admin)
        self.assertIn(registered.status, (200, 201, 409), registered.data)
        self.members('pp')
        mode = self.request('GET', '/v1/projects/pp/requirements/governance', token=self.tokens['alex'])
        self.assertEqual(200, mode.status, mode.data)
        simple = self.request('PUT', '/v1/projects/pp/requirements/governance',
                              {'mode': 'simple', 'expected_revision': mode.data['revision'],
                               'expected_sha256': mode.data['sha256']},
                              token=self.tokens['alex'], key='iv-simple-mode')
        self.assertEqual(200, simple.status, simple.data)
        made = self.bd('create', 'Interview job', '--type', 'epic', '--json')
        self.assertEqual(0, made.returncode, made.stderr)
        self.job = json.loads(made.stdout)['id']
        self.project = self.root / 'projects' / 'pp'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            rb.admin.provision_merge_slot(cls.root, 'pp')
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for signum, previous in getattr(cls, '_signals', {}).items():
            rb.signal.signal(signum, previous)
        cls._signals = {}
        rb.RealBdLabelAliasTests.__dict__['_stop_server'].__func__(cls)
        rb.remove_scratch(cls._tmp)

    def finished_interview(self, *, confirm_binding=True):
        """An interview finished as the guest's confirm leaves its folder (step 3c): items, marker, closed."""
        actor = {'id': self.ids['alex'], 'name': 'Alex', 'role': 'owner'}
        iid = interview_store.create(self.project, actor, 'Desk trader, rates',
                                     'Alex asked for your help with PP.')['id']
        interview_store.set_brief(self.project, iid, 'Collect settlement cutoff rules.', ['Cutoff', 'Holiday'])
        interview_store.post_question(self.project, iid, 'What is the cutoff?', 'op-q1', actor)
        interview_store.guest_post(self.project, iid, 'answer', 'Cutoff is 16:00.', 'op-a1', 'il-111111111111',
                                   'Guest')
        summary = interview_store.post_summary(self.project, iid, 'Summary: 16:00 cutoff.', DRAFTS, 'op-s1', actor)
        made = interview_store.add_items(self.project, iid, summary['sequence'],
                                         'Desk trader, rates (guest, invited by Alex)')
        interview_store.close(self.project, iid)
        if confirm_binding:
            interview_store.confirm_binding(self.project, iid, self.ids['alex'], '2026-12-16T10:00:00Z')
        return iid, summary['sequence'], made['items']

    def decision_fields(self, iid, item, operation_id):
        return {'operation': 'issue', 'source': 'interview', 'interview_id': iid, 'sequence': item['sequence'],
                'title': item['title'], 'text': item['text'], 'evidence': item['evidence'],
                'operation_id': operation_id}

    def test_all_three_record_shapes_carry_the_source_line_and_validate(self):
        iid, summary_sequence, items = self.finished_interview()
        req_item = next(item for item in items if item['item_kind'] == 'requirement')
        dec_item = next(item for item in items if item['item_kind'] == 'decision')
        evidence = 'orchestra:interview/%s#%d' % (iid, summary_sequence)
        source = 'Source: guest interview (%s)' % evidence
        alex = self.service.authenticate(self.tokens['alex'])
        casey = self.service.authenticate(self.tokens['casey'])

        # 1. A requirement and its acceptance, as _room_item_record writes them for an interview item.
        created = self.backend.owner_requirements(
            alex, 'pp', 'create', {'kind': 'requirement', 'title': req_item['title'], 'parent': self.job,
                                   'description': source + '\n\n' + req_item['text'] + '\n\n' + evidence},
            'iv-req-create-0001')
        accepted = self.backend.owner_requirements(
            alex, 'pp', 'accept', {'expected_revision': created['revision'], 'expected_sha256': created['sha256'],
                                   'pointer': evidence}, 'iv-req-accept-0001', created['id'])
        self.assertEqual(2, accepted['revision'])
        rows = self.export_rows()
        revisions = records.existing_revisions(next(row for row in rows if row.get('id') == created['id']))
        self.assertTrue(revisions[2]['description'].startswith(source + '\n'))
        self.assertEqual('guest interview', briefing.guest_interview_source(revisions[2]['description']))
        decision_id = self.backend.requirements_read('pp', ['get', created['id']])['acceptance']['decision']['decision_id']
        self.assertIn(evidence, next(row for row in rows if row.get('id') == decision_id).get('description') or '')

        # 2. A decision through the endpoint's room-decision, source: interview.
        reply = self.backend.room_decision(alex, 'pp', self.decision_fields(iid, dec_item, 'iv-dec-issue-0001'),
                                           'iv-dec-issue-0001')
        self.assertEqual(evidence, reply['evidence'])
        decision = next(row for row in self.export_rows() if row.get('id') == reply['decision_id'])
        self.assertTrue((decision.get('description') or '').startswith(source + '\n'))

        # 3. A proposal: the Source: line opens its text.
        body = {'schema_version': 1, 'operation': 'submit', 'submitter': 'account:' + self.ids['casey'],
                'target': {'kind': 'requirement-new'}, 'text': source + '\n\n' + req_item['text'],
                'rationale': req_item['title'], 'evidence': [evidence], 'operation_id': 'iv-prop-submit-0001'}
        proposal_records.validate_payload(dict(body))
        reply = self.backend.invoke('proposals.submit', casey, 'pp', {'command': 'submit', 'body': body},
                                    'iv-prop-submit-0001', target=evidence,
                                    capability=held.http_service.CAP_PROPOSALS)
        key = reply.get('key') or reply.get('id')
        found = None
        for row in self.export_rows():
            for comment in row.get('comments') or []:
                parsed = proposal_records.parse_revision(comment.get('text'))
                if parsed and parsed.get('key') == key:
                    found = parsed
        self.assertIsNotNone(found)
        self.assertTrue(found['text'].startswith(source + '\n'))
        self.assertEqual([evidence], found['evidence'])

        # 4. Decision kittrial-5bb.683 (Q4 = A): a contributor who is not a reader is refused the
        # interview, its items and its export, and shown the accepted records.
        for tail in ('', '/items', '/export?format=markdown', '/export?format=jsonl'):
            refused = self.request('GET', '/v1/projects/pp/interviews/%s%s' % (iid, tail), token=self.tokens['casey'])
            self.assertEqual(403, refused.status, (tail, refused.data))
        shown = self.request('GET', '/v1/projects/pp/requirements/%s' % created['id'], token=self.tokens['casey'])
        self.assertEqual(200, shown.status, shown.data)
        shown = self.request('GET', '/v1/projects/pp/tasks/%s' % decision['id'],
                             token=self.tokens['casey'])
        self.assertEqual(200, shown.status, shown.data)

    def test_room_decision_refuses_an_unconfirmed_binding_and_a_changed_item(self):
        iid, _sequence, items = self.finished_interview(confirm_binding=False)
        dec_item = next(item for item in items if item['item_kind'] == 'decision')
        alex = self.service.authenticate(self.tokens['alex'])
        with self.assertRaises(held.http_service.HttpError) as caught:
            self.backend.room_decision(alex, 'pp', self.decision_fields(iid, dec_item, 'iv-dec-unconf-0001'),
                                       'iv-dec-unconf-0001')
        self.assertEqual(409, caught.exception.status)
        self.assertIn('Confirm that the right person', str(caught.exception))
        interview_store.confirm_binding(self.project, iid, self.ids['alex'], '2026-12-16T10:00:00Z')
        with self.assertRaises(held.http_service.HttpError) as caught:
            self.backend.room_decision(alex, 'pp', dict(self.decision_fields(iid, dec_item, 'iv-dec-changed-0001'),
                                                        text='Another text.'), 'iv-dec-changed-0001')
        self.assertEqual(409, caught.exception.status)


# Borrow only the server fixture from RealBdLabelAliasTests, without re-running its own tests.
for _inherited in [k for k in dir(InterviewItemsRealBdTests)
                   if k.startswith('test_') and k not in InterviewItemsRealBdTests.__dict__]:
    setattr(InterviewItemsRealBdTests, _inherited, None)


if __name__ == '__main__':
    unittest.main()
