"""jjbp-j02.678 round 3: PM standing and the grant-author rule, conformed to the S1 authority page v3.1
(AUTHORITY-MODEL-687s1.md sections 2 and 3, with decisions .694, .696 and .698).

Pure: no HTTP, no disk. Each principal is the 7yem tuple (via, user_id, agent_id).

Round 3 rules under test:
- PM standing is held by the ACTING principal itself (page R2). Only a verified web session counts as a person.
  A credential never counts through its issuer's user id (its user_id IS its issuer, http_auth.py:3065).
- The superuser is a web SESSION only (P1), never a credential.
- Link state is tri-state (page R3): LIVE, STANDALONE, INDETERMINATE. STANDALONE needs a SUCCESSFUL read that
  finds no program.member-of entry AND an area store that never recorded a program id. Anything else that is not
  LIVE is INDETERMINATE and is NOT standalone (.696-3). In INDETERMINATE only the superuser and an Operator hold PM.
- StandingAuthors stores each grant author as the tuple and counts ONLY via='session' authors (addendum item 1).
- program_links.side_status outcomes: every None and 'left' outcome is INDETERMINATE (addendum item 2).
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lanefile import pm_standing as ps  # noqa: E402
import program_links  # noqa: E402

OWNER = 'usr_' + '0' * 16
COORD = 'usr_' + '1' * 16
PLAIN = 'usr_' + '2' * 16
SUPER = 'usr_' + '3' * 16
OFF = 'usr_' + '4' * 16
PROG = 'prog'
AREA = 'area1'
AGENT_A = 'agent_' + 'a' * 16
AGENT_B = 'agent_' + 'b' * 16


def session(user_id):
    return ('session', user_id, None)


def credential(user_id, agent_id=AGENT_A):
    return ('credential', user_id, agent_id)


LIVE_BOTH = ps.Link(ps.LIVE, (PROG,))
STANDALONE = ps.Link(ps.STANDALONE, ())
INDET = ps.Link(ps.INDETERMINATE, ())


def state():
    return {
        'users': {
            OWNER: {'id': OWNER, 'superuser': False, 'disabled': False},
            COORD: {'id': COORD, 'superuser': False, 'disabled': False},
            PLAIN: {'id': PLAIN, 'superuser': False, 'disabled': False},
            SUPER: {'id': SUPER, 'superuser': True, 'disabled': False},
            OFF: {'id': OFF, 'superuser': False, 'disabled': True},
        },
        'memberships': {
            PROG: {OWNER: 'owner', COORD: 'coordinator', PLAIN: 'contributor', SUPER: 'contributor'},
            AREA: {OWNER: 'owner', COORD: 'coordinator', PLAIN: 'contributor', SUPER: 'contributor'},
        },
    }


def decide(principal, link, *, host_operator=False, st=None):
    st = st or state()
    return ps.has_pm_standing(host_operator=host_operator, principal=principal, users=st['users'],
                              memberships=st['memberships'], project_id=AREA, link=link)


class HostRouteOperator(unittest.TestCase):
    def test_a_listed_host_operator_on_the_host_route_has_standing_in_every_link_state(self):
        for link in (LIVE_BOTH, STANDALONE, INDET):
            self.assertTrue(decide(None, link, host_operator=True))

    def test_a_request_that_names_an_operator_has_no_standing(self):
        # The SSH case: a request naming a listed operator has no host flag and no session principal.
        self.assertFalse(decide(None, LIVE_BOTH))
        self.assertFalse(decide(('key', 'operator-name', None), LIVE_BOTH))

    def test_host_operator_flag_must_be_true_not_truthy(self):
        self.assertFalse(decide(None, STANDALONE, host_operator='yes'))


class SuperuserIsASessionOnly(unittest.TestCase):
    def test_an_enabled_superuser_session_has_standing_in_every_link_state(self):
        for link in (LIVE_BOTH, STANDALONE, INDET):
            self.assertTrue(decide(session(SUPER), link))

    def test_a_disabled_superuser_session_has_no_standing(self):
        st = state()
        st['users'][SUPER]['disabled'] = True
        self.assertFalse(decide(session(SUPER), INDET, st=st))

    def test_a_truthy_superuser_flag_that_is_not_true_gives_no_standing(self):
        st = state()
        for flag in (1, 'yes', [1]):
            st['users'][PLAIN]['superuser'] = flag
            self.assertFalse(decide(session(PLAIN), INDET, st=st), flag)

    def test_a_credential_issued_by_a_superuser_is_never_superuser(self):
        self.assertFalse(decide(credential(SUPER), LIVE_BOTH))
        self.assertFalse(decide(credential(SUPER), INDET))
        self.assertFalse(decide(credential(SUPER), STANDALONE))


class LivePrograms(unittest.TestCase):
    def test_the_program_owner_and_coordinator_hold_standing_under_a_live_link(self):
        self.assertTrue(decide(session(OWNER), LIVE_BOTH))
        self.assertTrue(decide(session(COORD), LIVE_BOTH))

    def test_the_area_owner_alone_does_not_count_under_a_live_link(self):
        # Decision .696-3: with a LIVE link only the program's roles count, even for the project's own owner.
        st = state()
        st['memberships'][PROG] = {COORD: 'coordinator'}
        self.assertFalse(decide(session(OWNER), LIVE_BOTH, st=st))

    def test_a_contributor_has_no_standing_under_a_live_link(self):
        self.assertFalse(decide(session(PLAIN), LIVE_BOTH))


class Standalone(unittest.TestCase):
    def test_the_standalone_owner_is_pm(self):
        self.assertTrue(decide(session(OWNER), STANDALONE))

    def test_a_standalone_coordinator_is_not_pm(self):
        self.assertFalse(decide(session(COORD), STANDALONE))


class Indeterminate(unittest.TestCase):
    def test_the_owner_and_coordinator_have_no_standing_when_indeterminate(self):
        self.assertFalse(decide(session(OWNER), INDET))
        self.assertFalse(decide(session(COORD), INDET))

    def test_indeterminate_is_not_standalone(self):
        # The area owner would be PM if this were standalone; INDETERMINATE gives no program standing and no
        # standalone standing either.
        self.assertFalse(decide(session(OWNER), INDET))


class CredentialsNeverHoldPm(unittest.TestCase):
    def test_a_credential_whose_issuer_is_a_program_coordinator_has_no_standing(self):
        self.assertFalse(decide(credential(COORD), LIVE_BOTH))

    def test_a_credential_whose_issuer_is_the_standalone_owner_has_no_standing(self):
        self.assertFalse(decide(credential(OWNER), STANDALONE))

    def test_a_credential_of_a_superuser_issuer_has_no_standing_under_indeterminate(self):
        self.assertFalse(decide(credential(SUPER), INDET))


class Refusals(unittest.TestCase):
    def test_a_disabled_user_is_refused_even_as_owner(self):
        st = state()
        st['memberships'][AREA][OFF] = 'owner'
        self.assertFalse(decide(session(OFF), STANDALONE, st=st))

    def test_an_unknown_user_and_a_missing_principal_are_refused(self):
        self.assertFalse(decide(session('usr_' + 'f' * 16), LIVE_BOTH))
        self.assertFalse(decide(None, LIVE_BOTH))

    def test_a_non_string_user_id_is_refused(self):
        self.assertFalse(decide(('session', ['usr_' + '0' * 16], None), STANDALONE))

    def test_an_unreadable_state_is_refused(self):
        self.assertFalse(ps.has_pm_standing(principal=session(OWNER), users=None, memberships=None,
                                            project_id=AREA, link=STANDALONE))

    def test_a_malformed_principal_is_refused(self):
        self.assertFalse(decide(('session', OWNER), STANDALONE))
        self.assertFalse(decide(('session', OWNER, AGENT_A), STANDALONE))
        self.assertFalse(decide('usr_' + '0' * 16, STANDALONE))


class StandingAuthorsCountSessionsOnly(unittest.TestCase):
    def _authors(self, link, st=None):
        st = st or state()
        return ps.StandingAuthors(users=st['users'], memberships=st['memberships'], project_id=AREA, link=link)

    def test_a_session_superuser_author_counts(self):
        self.assertIn(session(SUPER), self._authors(LIVE_BOTH))

    def test_a_session_program_coordinator_author_counts_under_a_live_link(self):
        self.assertIn(session(COORD), self._authors(LIVE_BOTH))

    def test_a_bare_name_or_bare_id_never_counts(self):
        authors = self._authors(LIVE_BOTH)
        self.assertNotIn(SUPER, authors)
        self.assertNotIn('operator-name', authors)

    def test_an_author_who_lost_standing_no_longer_counts(self):
        st = state()
        st['memberships'][PROG][COORD] = 'contributor'
        self.assertNotIn(session(COORD), self._authors(LIVE_BOTH, st))

    def test_a_credential_author_never_counts_through_its_issuer(self):
        # Addendum item 1: a credential issued by a superuser, or by a program coordinator, does not count.
        authors = self._authors(LIVE_BOTH)
        self.assertNotIn(credential(SUPER), authors)
        self.assertNotIn(credential(COORD), authors)
        self.assertNotIn(credential(OWNER), self._authors(STANDALONE))

    def test_a_session_tuple_that_names_an_agent_does_not_count(self):
        self.assertNotIn(('session', SUPER, AGENT_A), self._authors(LIVE_BOTH))

    def test_a_malformed_author_tuple_does_not_count(self):
        authors = self._authors(LIVE_BOTH)
        self.assertNotIn(('session', SUPER), authors)
        self.assertNotIn(['session', SUPER, None], authors)
        self.assertNotIn(None, authors)

    def test_under_indeterminate_only_a_session_superuser_counts(self):
        authors = self._authors(INDET)
        self.assertIn(session(SUPER), authors)
        self.assertNotIn(session(OWNER), authors)
        self.assertNotIn(session(COORD), authors)


def link_item(key, accepted_by, statement, state_name='accepted', authority=True):
    record = {'statement': statement}
    if authority:
        record['authority'] = {'type': 'decision'}
    return {'key': key, 'state': state_name, 'accepted_by': accepted_by, 'record': record}


class LinkStateTriState(unittest.TestCase):
    """live_link(project) returns LIVE (both sides in), STANDALONE (successful read, no member-of, area store
    never recorded a program), or INDETERMINATE (everything else)."""

    def _run(self, items, *, recorded=None, people=None, items_raises=False, people_raises=False):
        st = state()

        def items_of(project):
            if items_raises:
                raise RuntimeError('unreadable')
            return dict(items.get(project, {}))

        def people_of(projects):
            if people_raises:
                raise RuntimeError('unreadable')
            return program_links.link_people(st, projects)
        return ps.live_link(AREA, items_of, people_of, recorded_program_of=recorded)

    def _live_items(self, *, area='State: in', program='State: in', accepted_by=OWNER):
        return {
            AREA: {'program.member-of': link_item('program.member-of', OWNER, 'Program: %s\n%s' % (PROG, area))},
            PROG: {'program.area.' + AREA: link_item('program.area.' + AREA, accepted_by,
                                                     'Area: %s\n%s' % (AREA, program))},
        }

    def test_both_sides_in_is_live(self):
        self.assertEqual(self._run(self._live_items()), ps.Link(ps.LIVE, (PROG,)))

    def test_no_member_of_and_a_successful_read_with_no_recorded_program_is_standalone(self):
        self.assertEqual(self._run({}, recorded=lambda p: None), ps.Link(ps.STANDALONE, ()))

    def test_no_member_of_but_the_area_store_recorded_a_program_is_indeterminate(self):
        self.assertEqual(self._run({}, recorded=lambda p: PROG), INDET)

    def test_no_member_of_with_no_way_to_read_the_area_store_is_indeterminate(self):
        # The area-store source is not wired on main: without it a missing link is never standalone.
        self.assertEqual(self._run({}), INDET)

    def test_an_unreadable_area_store_is_indeterminate(self):
        def boom(project):
            raise RuntimeError('unreadable')
        self.assertEqual(self._run({}, recorded=boom), INDET)

    def test_an_unreadable_items_read_is_indeterminate_and_never_standalone(self):
        self.assertEqual(self._run({}, items_raises=True, recorded=lambda p: None), INDET)

    def test_an_unreadable_people_read_is_indeterminate(self):
        self.assertEqual(self._run(self._live_items(), people_raises=True), INDET)

    def test_a_null_own_record_is_indeterminate(self):
        items = {AREA: {'program.member-of': {'key': 'program.member-of', 'state': 'accepted',
                                              'accepted_by': OWNER, 'record': None}}}
        self.assertEqual(self._run(items, recorded=lambda p: None), INDET)

    def test_a_one_sided_link_is_indeterminate(self):
        items = {AREA: self._live_items()[AREA]}
        self.assertEqual(self._run(items, recorded=lambda p: None), INDET)

    def test_a_superseded_own_side_is_indeterminate(self):
        items = self._live_items()
        items[AREA]['program.member-of']['state'] = 'superseded'
        self.assertEqual(self._run(items), INDET)

    def test_a_superseded_other_side_is_indeterminate(self):
        items = self._live_items()
        items[PROG]['program.area.' + AREA]['state'] = 'superseded'
        self.assertEqual(self._run(items), INDET)

    def test_a_left_statement_on_either_side_is_indeterminate(self):
        self.assertEqual(self._run(self._live_items(area='State: left')), INDET)
        self.assertEqual(self._run(self._live_items(program='State: left')), INDET)

    def test_a_side_accepted_by_a_non_owner_is_indeterminate(self):
        self.assertEqual(self._run(self._live_items(accepted_by=COORD)), INDET)

    def test_a_project_linked_to_itself_is_indeterminate(self):
        items = {AREA: {'program.member-of': link_item('program.member-of', OWNER, 'Program: %s\nState: in' % AREA),
                        'program.area.' + AREA: link_item('program.area.' + AREA, OWNER,
                                                          'Area: %s\nState: in' % AREA)}}
        self.assertEqual(self._run(items, recorded=lambda p: None), INDET)

    def test_a_link_naming_another_project_is_indeterminate(self):
        items = self._live_items()
        items[AREA]['program.member-of']['record']['statement'] = 'Program: other\nState: in'
        self.assertEqual(self._run(items), INDET)

    def test_a_malformed_statement_is_indeterminate(self):
        items = self._live_items()
        items[AREA]['program.member-of']['record']['statement'] = 'no program line here'
        self.assertEqual(self._run(items, recorded=lambda p: None), INDET)

    def test_a_link_with_no_authority_is_indeterminate(self):
        items = self._live_items()
        items[AREA]['program.member-of']['record'].pop('authority')
        self.assertEqual(self._run(items), INDET)

    def test_an_area_that_links_itself_is_indeterminate(self):
        items = {AREA: {'program.member-of': link_item('program.member-of', OWNER,
                                                       'Program: %s\nState: in' % AREA)}}
        self.assertEqual(self._run(items), INDET)


class EverySideStatusOutcomeIsIndeterminate(unittest.TestCase):
    """Addendum item 2: each side_status None outcome, and 'left', is INDETERMINATE and never STANDALONE."""

    def _people(self):
        return program_links.link_people(state(), {PROG, AREA})

    def _link_for(self, item):
        items = {AREA: {'program.member-of': item}}
        st = state()
        return ps.live_link(AREA, lambda p: dict(items.get(p, {})),
                            lambda projects: program_links.link_people(st, projects),
                            recorded_program_of=lambda p: None)

    def _base(self, **changes):
        item = link_item('program.member-of', OWNER, 'Program: %s\nState: in' % PROG)
        item.update(changes)
        return item

    def test_a_missing_record_is_indeterminate(self):
        self.assertEqual(self._link_for(self._base(record=None)), INDET)

    def test_an_unaccepted_record_is_indeterminate(self):
        self.assertEqual(self._link_for(self._base(state='proposed')), INDET)

    def test_a_non_owner_acceptance_is_indeterminate(self):
        self.assertEqual(self._link_for(self._base(accepted_by=PLAIN)), INDET)

    def test_a_decision_less_record_is_indeterminate(self):
        self.assertEqual(self._link_for(link_item('program.member-of', OWNER, 'Program: %s\nState: in' % PROG,
                                                  authority=False)), INDET)

    def test_a_malformed_statement_is_indeterminate(self):
        self.assertEqual(self._link_for(self._base(record={'statement': 'junk', 'authority': {'type': 'decision'}})),
                         INDET)

    def test_a_superseded_record_reads_as_left_and_is_indeterminate(self):
        self.assertEqual(self._link_for(self._base(state='superseded')), INDET)

    def test_a_valid_left_is_indeterminate_not_standalone(self):
        # Decision .698 Q5: no owner PM after a retire; the page keeps a valid 'left' out of STANDALONE.
        self.assertEqual(self._link_for(self._base(state='superseded')).state, ps.INDETERMINATE)

    def test_every_outcome_maps_to_a_non_standalone_state(self):
        for change in ({'record': None}, {'state': 'proposed'}, {'accepted_by': PLAIN},
                       {'state': 'superseded'}):
            self.assertNotEqual(self._link_for(self._base(**change)).state, ps.STANDALONE, change)


class GrantAuthorsAreTupleStored(unittest.TestCase):
    """The stored author is a tuple; the grant's writer identity is matched by tuple (addendum R11)."""

    def test_authors_are_checked_as_tuples_not_as_names(self):
        authors = ps.StandingAuthors(users=state()['users'], memberships=state()['memberships'],
                                     project_id=AREA, link=LIVE_BOTH)
        self.assertIsInstance(session(SUPER), tuple)
        self.assertIn(session(SUPER), authors)


if __name__ == '__main__':
    unittest.main()
