"""jjbp-j02.678 Q-R2-1 (= kittrial-yncq Q1): PM standing for the ops-task writer grant. Pure: no HTTP, no disk.

One positive per route, one refusal per refused case, and the SSH case that NAMES a listed operator (refused).
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lanefile import pm_standing as ps  # noqa: E402

OWNER = 'usr_' + '0' * 16
COORD = 'usr_' + '1' * 16
PLAIN = 'usr_' + '2' * 16
SUPER = 'usr_' + '3' * 16
OFF = 'usr_' + '4' * 16
PROG = 'prog'
AREA = 'area1'


def state(**extra):
    base = {
        'users': {
            OWNER: {'id': OWNER, 'superuser': False, 'disabled': False},
            COORD: {'id': COORD, 'superuser': False, 'disabled': False},
            PLAIN: {'id': PLAIN, 'superuser': False, 'disabled': False},
            SUPER: {'id': SUPER, 'superuser': True, 'disabled': False},
            OFF: {'id': OFF, 'superuser': False, 'disabled': True},
        },
        'memberships': {
            PROG: {OWNER: 'owner', COORD: 'coordinator', PLAIN: 'contributor'},
            AREA: {OWNER: 'owner', COORD: 'coordinator', PLAIN: 'contributor'},
        },
    }
    base.update(extra)
    return base


def decide(st, **kw):
    return ps.has_pm_standing(users=st['users'], memberships=st['memberships'], **kw)


class RouteOneHostOperator(unittest.TestCase):
    def test_a_listed_host_operator_on_the_host_route_has_standing(self):
        self.assertTrue(ps.has_pm_standing(host_operator=True, project_id=AREA))

    def test_a_host_operator_flag_is_not_a_session_name(self):
        # The SSH case: a request that NAMES a listed operator as actor has no host flag and no session user.
        st = state()
        self.assertFalse(decide(st, session_user_id='operator-name', project_id=AREA))


class RouteTwoSuperuser(unittest.TestCase):
    def test_an_enabled_superuser_session_has_standing(self):
        self.assertTrue(decide(state(), session_user_id=SUPER, project_id=AREA))

    def test_a_disabled_superuser_session_has_no_standing(self):
        st = state()
        st['users'][SUPER]['disabled'] = True
        self.assertFalse(decide(st, session_user_id=SUPER, project_id=AREA))


class RouteThreeCoordinator(unittest.TestCase):
    def test_owner_of_the_live_program_has_standing(self):
        self.assertTrue(decide(state(), session_user_id=OWNER, project_id=AREA, live_programs=[PROG]))

    def test_coordinator_of_the_live_program_has_standing(self):
        self.assertTrue(decide(state(), session_user_id=COORD, project_id=AREA, live_programs=[PROG]))

    def test_owner_of_the_area_alone_does_not_count_with_a_live_program(self):
        # Rule 3 names the PROGRAM's roles when a live link exists; the area's own role does not count there.
        st = state()
        st['memberships'][PROG] = {COORD: 'coordinator'}
        self.assertFalse(decide(st, session_user_id=OWNER, project_id=AREA, live_programs=[PROG]))

    def test_standalone_project_counts_only_its_owner(self):
        self.assertTrue(decide(state(), session_user_id=OWNER, project_id=AREA, live_programs=[]))
        self.assertFalse(decide(state(), session_user_id=COORD, project_id=AREA, live_programs=[]))


class Refusals(unittest.TestCase):
    def test_a_contributor_has_no_standing(self):
        self.assertFalse(decide(state(), session_user_id=PLAIN, project_id=AREA, live_programs=[PROG]))

    def test_a_coordinator_of_a_non_live_link_has_no_standing(self):
        # A draft or retired link is not live, so live_programs is empty and only the project's owner counts.
        self.assertFalse(decide(state(), session_user_id=COORD, project_id=AREA, live_programs=[]))

    def test_a_disabled_user_is_refused_even_as_owner(self):
        st = state()
        st['memberships'][AREA][OFF] = 'owner'
        self.assertFalse(decide(st, session_user_id=OFF, project_id=AREA))

    def test_an_unknown_user_and_no_session_are_refused(self):
        self.assertFalse(decide(state(), session_user_id='usr_' + 'f' * 16, project_id=AREA))
        self.assertFalse(decide(state(), session_user_id=None, project_id=AREA))

    def test_a_non_string_session_id_is_refused(self):
        self.assertFalse(decide(state(), session_user_id=['usr_' + '0' * 16], project_id=AREA))

    def test_unreadable_state_is_refused(self):
        self.assertFalse(ps.has_pm_standing(session_user_id=OWNER, users=None, memberships=None, project_id=AREA))

    def test_host_operator_flag_must_be_true_not_truthy(self):
        self.assertFalse(ps.has_pm_standing(host_operator='yes', session_user_id=None, project_id=AREA))


class AuthorsWhenRead(unittest.TestCase):
    def test_a_superuser_author_counts_and_an_unknown_author_does_not(self):
        st = state()
        authors = ps.StandingAuthors(users=st['users'], memberships=st['memberships'], project_id=AREA,
                                     live_programs=[])
        self.assertIn(SUPER, authors)
        self.assertNotIn('operator-name', authors)
        self.assertNotIn(PLAIN, authors)

    def test_standing_lost_after_the_grant_no_longer_counts(self):
        st = state()
        st['memberships'][AREA][OWNER] = 'contributor'
        authors = ps.StandingAuthors(users=st['users'], memberships=st['memberships'], project_id=AREA,
                                     live_programs=[])
        self.assertNotIn(OWNER, authors)


def link_item(key, accepted_by, statement):
    return {'key': key, 'state': 'accepted', 'accepted_by': accepted_by,
            'record': {'statement': statement, 'authority': {'type': 'decision'}}}


class LiveProgram(unittest.TestCase):
    def _items(self, *, area_side='State: in', program_side='State: in', owner_program_side=OWNER):
        return {
            AREA: {'program.member-of': link_item('program.member-of', OWNER,
                                                   'Program: %s\n%s' % (PROG, area_side))},
            PROG: {'program.area.' + AREA: link_item('program.area.' + AREA, owner_program_side,
                                                     'Area: %s\n%s' % (AREA, program_side))},
        }

    def _people(self, items_map):
        from program_links import link_people
        st = state()

        def people_of(projects):
            return link_people(st, projects)
        return people_of

    def test_both_sides_live_gives_the_program(self):
        items = self._items()
        got = ps.live_program_of(AREA, lambda p: items.get(p, {}), self._people(items))
        self.assertEqual(got, [PROG])

    def test_a_program_side_that_says_left_is_not_live(self):
        items = self._items(program_side='State: left')
        self.assertEqual(ps.live_program_of(AREA, lambda p: items.get(p, {}), self._people(items)), [])

    def test_an_area_side_that_says_left_is_not_live(self):
        items = self._items(area_side='State: left')
        self.assertEqual(ps.live_program_of(AREA, lambda p: items.get(p, {}), self._people(items)), [])

    def test_a_side_accepted_by_a_non_owner_is_not_live(self):
        items = self._items(owner_program_side=COORD)
        self.assertEqual(ps.live_program_of(AREA, lambda p: items.get(p, {}), self._people(items)), [])

    def test_a_project_with_no_member_of_has_no_live_program(self):
        self.assertEqual(ps.live_program_of(AREA, lambda p: {}, self._people({})), [])


if __name__ == '__main__':
    unittest.main()
