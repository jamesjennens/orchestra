"""kittrial-5bb.668: a contribution CARRIED for a named external file-route builder lane (review_workflow).

The design VERIFIED 2026-12-06 06:36Z (C1-C4), with the PM's Q2/Q3 (06:37Z):
- `contribute` may carry `carried_for: {"lane": NAME}`; the server stamps the lane's LISTED vendor and model family
  (external-lanes.json), so nothing about the builder is self-declared. The carrier stays the native author.
- Writing it needs the installation setting external_builder_contributions AND independent_approval (C1); the carrier
  is the task's assignee AND a listed operator; the lane is on the list and is not a known actor (session registry,
  C3; unreadable fails closed); a follow-on names the same lane.
- `approve` of a carried contribution names `reviewer_lane: {"lane": NAME}` from the same list. It is refused when the
  reviewer lane's listed vendor equals the builder's (a HARD refusal, Q2), when independent_approval is off (C1), and
  for the carrier's, the assignee's or the builder lane's party.
- Uncarried contributions are unaffected.
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import review_workflow as rw  # noqa: E402
import external_lanes  # noqa: E402
from requirements import canonical_bytes  # noqa: E402

TASK = 'trial-task'
CARRIER = 'coord'
APPROVER = 'pmapprover'
LANES = {'zcbuild': {'vendor': 'zai', 'model_family': 'glm'},
         'agyim': {'vendor': 'google', 'model_family': 'gemini'},
         'codexg': {'vendor': 'openai', 'model_family': 'gpt'},
         'glmrev': {'vendor': 'zai', 'model_family': 'glm'}}
ON = dict(external_builder=True, independent_approval=True)


def contribute(opid='send-1', carried=('zcbuild',), commit='a' * 40, previous=None, **more):
    body = dict(schema_version=1, operation='contribute', operation_id=opid, task=TASK, previous=previous,
                repository='ssh://git/example', commit=commit, base_commit='b' * 40,
                delivery=dict(kind='bundle', path='server:/rev.bundle', sha256='c' * 64),
                summary='Carried delivery', supersedes=None)
    if carried:
        body['carried_for'] = {'lane': carried[0]}
    body.update(more)
    return body


def approve(contribution, opid='approve-1', lane='agyim', previous=None):
    body = dict(schema_version=1, operation='approve', operation_id=opid, task=TASK,
                previous=previous or contribution, contribution=contribution, summary='Reviewed and approved')
    if lane:
        body['reviewer_lane'] = {'lane': lane}
    return body


class Chain:
    def __init__(self, assignee=CARRIER):
        self.rows = [dict(id=TASK, title='Synthetic task', issue_type='task', status='open', assignee=assignee,
                          labels=[], comments=[], created_by='someone', created_at='2026-09-15T00:00:00Z')]

    def issue(self):
        return self.rows[0]

    def run_as(self, actor):
        def run(args):
            if args[0] == 'comments' and args[1] == 'add':
                cid = 'comment-%d' % (len(self.issue()['comments']) + 1)
                self.issue()['comments'].append(dict(id=cid, author=actor, created_at='2026-09-17T00:00:00Z',
                                                     text=args[3]))
                return json.dumps(dict(id=cid))
            raise AssertionError('unexpected native call %r' % (args,))
        return run

    def write(self, actor, body, operators=(CARRIER, APPROVER), owners=None, lanes=LANES, **settings):
        return rw.execute(self.rows, TASK, actor, body, self.run_as(actor), operators=list(operators),
                          owners=owners if owners is not None else {CARRIER: 'coordp', APPROVER: 'pmp'},
                          lanes=lanes, ci_gate={'mode': 'off'}, **settings)

    def stored(self, index=-1):
        text = self.issue()['comments'][index]['text']
        return json.loads(text[len(rw.PREFIX):])

    def carried(self, **settings):
        result = self.write(CARRIER, contribute(), **dict(ON, **settings))
        return result['comment_id']


class Contribute(unittest.TestCase):
    def test_the_server_stamps_the_listed_lane_and_the_carrier_stays_the_author(self):
        chain = Chain()
        chain.carried()
        self.assertEqual({'lane': 'zcbuild', 'vendor': 'zai', 'model_family': 'glm'}, chain.stored()['carried_for'])
        self.assertEqual(CARRIER, chain.issue()['comments'][-1]['author'])
        state = rw.project(chain.issue())
        self.assertEqual('zcbuild', state['contribution']['carried_for']['lane'])
        self.assertEqual(CARRIER, state['contribution']['author'])

    def test_it_needs_the_setting_and_independent_approval(self):
        for settings in (dict(external_builder=False, independent_approval=True),
                         dict(external_builder=True, independent_approval=False), {}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                Chain().write(CARRIER, contribute(), **settings)

    def test_the_carrier_is_the_assignee_and_a_listed_operator(self):
        with self.assertRaises(ValueError):
            Chain(assignee=APPROVER).write(CARRIER, contribute(), **ON)            # not the assignee
        with self.assertRaises(ValueError):
            Chain().write(CARRIER, contribute(), operators=(APPROVER,), **ON)     # not a listed operator

    def test_an_unknown_lane_is_refused_with_the_operator_action(self):
        with self.assertRaises(ValueError) as caught:
            Chain().write(CARRIER, contribute(carried=('nobody',)), **ON)
        self.assertIn('an operator must add it', str(caught.exception))

    def test_a_lane_that_is_a_known_actor_or_principal_is_refused(self):
        for owners in ({CARRIER: 'coordp', 'zcbuild': 'someone'}, {CARRIER: 'coordp', 'x/session': 'zcbuild'}):
            with self.subTest(owners=owners), self.assertRaises(ValueError):
                Chain().write(CARRIER, contribute(), owners=owners, **ON)

    def test_an_unreadable_list_or_registry_fails_closed(self):
        def broken():
            raise external_lanes.LanesUnreadable('external-lanes.json is not JSON')

        def no_registry():
            raise ValueError('the session registry could not be read')
        with self.assertRaises(ValueError):
            Chain().write(CARRIER, contribute(), lanes=broken, **ON)
        with self.assertRaises(ValueError):
            Chain().write(CARRIER, contribute(), owners=no_registry, **ON)

    def test_unreadable_known_names_fail_closed(self):
        # r2 (pins, M13): the route's accounts and agents loader failing refuses.
        def unreadable():
            raise ValueError('the authority document could not be read')
        with self.assertRaises(ValueError):
            Chain().write(CARRIER, contribute(), known_names=unreadable, **ON)
        with self.assertRaises(ValueError):
            Chain().write(CARRIER, contribute(), known_names={'zcbuild'}, **ON)

    def test_a_caller_cannot_declare_the_vendor(self):
        body = contribute()
        body['carried_for'] = {'lane': 'zcbuild', 'vendor': 'google', 'model_family': 'gemini'}
        with self.assertRaises(ValueError):
            Chain().write(CARRIER, body, **ON)

    def test_a_follow_on_names_the_same_lane(self):
        chain = Chain()
        first = chain.carried()
        with self.assertRaises(ValueError):
            chain.write(CARRIER, contribute(opid='send-2', carried=('codexg',), commit='d' * 40, previous=first,
                                            supersedes=first), **ON)
        chain.write(CARRIER, contribute(opid='send-3', commit='d' * 40, previous=first, supersedes=first), **ON)
        self.assertEqual('zcbuild', chain.stored()['carried_for']['lane'])

    def test_an_exact_retry_of_a_carried_contribute_is_recognised(self):
        # r2 (Neon 3): the stored record is stamped, the retry sends {"lane"}: the retry must match, by lane.
        chain = Chain()
        chain.carried()
        again = chain.write(CARRIER, contribute(), **ON)
        self.assertTrue(again['reconciled'])
        self.assertEqual(1, len(chain.issue()['comments']))
        for body in (contribute(carried=('codexg',)),):
            with self.subTest(lane='codexg'), self.assertRaises(ValueError):
                chain.write(CARRIER, body, **ON)
        forged = contribute()
        forged['carried_for'] = {'lane': 'zcbuild', 'vendor': 'zai', 'model_family': 'glm'}
        with self.assertRaises(ValueError):
            chain.write(CARRIER, forged, **ON)

    def test_the_lane_stays_for_the_task(self):
        # r2 (Neon OBSERVATION, decided): a task carried for a lane stays carried for it. An uncarried follow-on is
        # refused, and so is a carried one for another lane anywhere later in the chain.
        chain = Chain()
        first = chain.carried()
        with self.assertRaises(ValueError):
            chain.write(CARRIER, contribute(opid='send-2', carried=(), commit='d' * 40, previous=first,
                                            supersedes=first), **ON)
        # a chain where an uncarried revision sits between (written around the rule): the next carried one must still
        # name the first lane
        plain = contribute(opid='send-3', carried=(), commit='e' * 40, previous=first, supersedes=first)
        chain.issue()['comments'].append(dict(id='plain', author=CARRIER, created_at='2026-09-18T00:00:00Z',
                                              text=rw.PREFIX + canonical_bytes(plain).decode()))
        with self.assertRaises(ValueError):
            chain.write(CARRIER, contribute(opid='send-4', carried=('codexg',), commit='f' * 40, previous='plain',
                                            supersedes='plain'), **ON)

    def test_an_uncarried_contribution_is_unaffected(self):
        chain = Chain()
        chain.write(CARRIER, contribute(carried=()))
        self.assertNotIn('carried_for', chain.stored())
        result = chain.write(APPROVER, approve(chain.issue()['comments'][-1]['id'], lane=None))
        self.assertFalse(result['reconciled'])


class Approve(unittest.TestCase):
    def carried_chain(self):
        chain = Chain()
        return chain, chain.carried()

    def test_a_different_vendor_approves(self):
        chain, cid = self.carried_chain()
        chain.write(APPROVER, approve(cid, lane='agyim'), **ON)
        self.assertEqual({'lane': 'agyim', 'vendor': 'google', 'model_family': 'gemini'}, chain.stored()['reviewer_lane'])

    def test_the_same_vendor_is_refused_hard(self):
        chain, cid = self.carried_chain()
        with self.assertRaises(ValueError) as caught:
            chain.write(APPROVER, approve(cid, lane='glmrev'), **ON)
        self.assertIn('zai', str(caught.exception))
        self.assertEqual(1, len(chain.issue()['comments']))                    # nothing written

    def test_an_unknown_or_missing_reviewer_lane_is_refused(self):
        chain, cid = self.carried_chain()
        with self.assertRaises(ValueError) as caught:
            chain.write(APPROVER, approve(cid, lane='nobody'), **ON)
        self.assertIn('an operator must add it', str(caught.exception))
        with self.assertRaises(ValueError):
            chain.write(APPROVER, approve(cid, lane=None), **ON)

    def test_independent_approval_turned_off_afterwards_refuses(self):
        chain, cid = self.carried_chain()
        with self.assertRaises(ValueError):
            chain.write(APPROVER, approve(cid), external_builder=True, independent_approval=False)

    def test_the_carrier_and_the_builder_lane_party_cannot_approve(self):
        chain, cid = self.carried_chain()
        with self.assertRaises(ValueError):
            chain.write(CARRIER, approve(cid), **ON)
        with self.assertRaises(ValueError):
            chain.write('zcbuild', approve(cid), operators=(CARRIER, APPROVER, 'zcbuild'),
                        owners={CARRIER: 'coordp', APPROVER: 'pmp'}, **ON)

    def test_an_exact_retry_of_a_carried_approve_is_recognised(self):
        # r2 (Neon 3)
        chain, cid = self.carried_chain()
        chain.write(APPROVER, approve(cid), **ON)
        again = chain.write(APPROVER, approve(cid), **ON)
        self.assertTrue(again['reconciled'])
        self.assertEqual(2, len(chain.issue()['comments']))
        with self.assertRaises(ValueError):
            chain.write(APPROVER, approve(cid, lane='codexg'), **ON)

    def test_the_builder_lanes_listing_must_still_match_its_stamp(self):
        # r2 (combined RC, approve-current-listing): an operator relisted zcbuild zai -> google after the
        # contribution; a google reviewer then passed against the old stamp. The builder lane is looked up again and
        # a disagreement refuses (an operator reconciles).
        chain, cid = self.carried_chain()
        relisted = dict(LANES, zcbuild={'vendor': 'google', 'model_family': 'gemini'})
        with self.assertRaises(ValueError) as caught:
            chain.write(APPROVER, approve(cid, lane='codexg'), lanes=relisted, **ON)
        self.assertIn('zcbuild', str(caught.exception))
        delisted = {name: entry for name, entry in LANES.items() if name != 'zcbuild'}
        with self.assertRaises(ValueError):
            chain.write(APPROVER, approve(cid, lane='codexg'), lanes=delisted, **ON)

    def test_the_builder_lane_is_not_its_own_reviewer(self):
        chain, cid = self.carried_chain()
        with self.assertRaises(ValueError) as caught:
            chain.write(APPROVER, approve(cid, lane='zcbuild'), **ON)
        self.assertIn('its own reviewer', str(caught.exception))

    def test_the_setting_is_needed_at_approve_too(self):
        # r2 (pins, M10)
        chain, cid = self.carried_chain()
        with self.assertRaises(ValueError) as caught:
            chain.write(APPROVER, approve(cid), external_builder=False, independent_approval=True)
        self.assertIn('external_builder_contributions', str(caught.exception))

    def test_a_reviewer_lane_on_an_uncarried_approve_is_refused(self):
        chain = Chain()
        chain.write(CARRIER, contribute(carried=()))
        with self.assertRaises(ValueError):
            chain.write(APPROVER, approve(chain.issue()['comments'][-1]['id'], lane='agyim'), **ON)


class TheLaterGates(unittest.TestCase):
    """reviewed, integrated and the merge slot ask independent_approval_state: a carried contribution qualifies only
    with a listed reviewer lane of another vendor, so a record written around the write rules opens nothing."""

    def forged(self, reviewer):
        chain = Chain()
        cid = chain.carried()
        body = approve(cid, lane=None)
        if reviewer is not None:
            body['reviewer_lane'] = reviewer
        chain.issue()['comments'].append(dict(id='forged', author=APPROVER, created_at='2026-09-18T00:00:00Z',
                                              text=rw.PREFIX + canonical_bytes(body).decode()))
        return rw.independent_approval_state(chain.issue(), owners={CARRIER: 'coordp', APPROVER: 'pmp'})

    def test_an_approval_with_another_vendor_qualifies(self):
        self.assertEqual((True, None), self.forged({'lane': 'agyim', 'vendor': 'google', 'model_family': 'gemini'}))

    def test_an_approval_from_the_builder_lanes_party_does_not(self):
        # r2 (Neon RECOMMENDED, mutant M5b): the later gates' builder-party comparison.
        chain = Chain()
        cid = chain.carried()
        body = approve(cid, lane=None)
        body['reviewer_lane'] = {'lane': 'agyim', 'vendor': 'google', 'model_family': 'gemini'}
        chain.issue()['comments'].append(dict(id='forged', author='zcbuild', created_at='2026-09-18T00:00:00Z',
                                              text=rw.PREFIX + canonical_bytes(body).decode()))
        allowed, reason = rw.independent_approval_state(chain.issue(), owners={CARRIER: 'coordp', APPROVER: 'pmp'})
        self.assertFalse(allowed)
        self.assertIn('builder lane', reason)

    def test_no_reviewer_lane_or_the_same_vendor_does_not(self):
        for reviewer in (None, {'lane': 'glmrev', 'vendor': 'zai', 'model_family': 'glm'}, {'lane': 'agyim'}):
            with self.subTest(reviewer=reviewer):
                allowed, reason = self.forged(reviewer)
                self.assertFalse(allowed)
                self.assertIn('zcbuild', reason)


class ThePin(unittest.TestCase):
    """The standards pin of a carried contribution records the builder lane's LISTED model family, labelled as listed
    (C4); an uncarried one keeps the declared tool and model."""

    def test_a_carried_pin_is_the_listed_family_labelled_listed(self):
        import work
        listed = {'lane': 'zcbuild', 'vendor': 'zai', 'model_family': 'glm'}
        self.assertEqual(('listed for lane zcbuild', 'glm'),
                         work.pin_tool_model({'carried_for': listed}, {'declared_tool': 'x', 'declared_model': 'y'}))
        self.assertEqual(('x', 'y'), work.pin_tool_model({}, {'declared_tool': 'x', 'declared_model': 'y'}))


class OlderReaders(unittest.TestCase):
    def test_an_older_reader_fails_closed_on_a_carried_record(self):
        # The reader at main 986aa976 refuses any unknown field (RW:713-727) and then the whole history
        # (RW:1541-1549): it never misreads a carried record as the carrier's own plain contribution.
        chain = Chain()
        chain.carried()
        body = chain.stored()
        legacy_allowed = (rw.COMMON | rw.EXTRA['contribute'] | {'follows'})
        self.assertTrue(set(body) - legacy_allowed)          # the carried record has a field the old reader refuses


if __name__ == '__main__':
    unittest.main()
