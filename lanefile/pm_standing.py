"""jjbp-j02.678 round 3: PM standing for the ops-task writer grant, conformed to the S1 authority page v3.1
(AUTHORITY-MODEL-687s1.md sections 2 and 3; decisions .694, .696 and .698).

THIS FILE IS THE SWAP POINT. It is replaced by S1's shared derivation (kittrial-5bb.687.1, follow-up
kittrial-5bb.697) when that lands. Keep every caller on these names.

Rules implemented here:
- Principals are the 7yem tuple ``(via, user_id, agent_id)``. Only a well-formed SESSION tuple counts as a person.
  A credential's ``user_id`` is its ISSUER (http_auth.py:3065), so a credential never holds PM standing through
  it: the issuer's superuser flag and roles are not inherited (page R2, P2).
- An Operator (``host_operator=True``, from the host route only, after the operator-list check) holds PM.
- The superuser is a web SESSION only (P1). It holds PM in every link state.
- PM standing by link state (page section 2, PM row and R3):
  - LIVE: the acting person's own owner or coordinator role in the LIVE program only. The area's own role does not
    count (decision .696-3).
  - STANDALONE: the area owner (page Q8).
  - INDETERMINATE: nothing but the superuser and an Operator (page Q5; .696-3: no program standing and NOT
    standalone).
- ``live_link`` is tri-state (page R3). STANDALONE needs a SUCCESSFUL read that finds no ``program.member-of``
  entry AND an area store that never recorded a program id. Every other non-LIVE outcome is INDETERMINATE,
  including a valid 'left' (page Q5) and every ``program_links.side_status`` None outcome.

Pure: the caller reads the state and passes it in. Nothing a request names is an input.
"""
from collections import namedtuple

import program_links

LIVE = 'live'
STANDALONE = 'standalone'
INDETERMINATE = 'indeterminate'

#: The link state the grant path uses. ``programs`` is ``()`` unless ``state == LIVE`` (then one program).
Link = namedtuple('Link', 'state programs')

#: Program roles that count under a LIVE link.
COORDINATING = frozenset({'owner', 'coordinator'})


def _verified_person(principal):
    """The user id of a well-formed SESSION tuple, else None. A list, a bare string, a credential or a session that
    names an agent is not a verified person."""
    if not isinstance(principal, tuple) or len(principal) != 3:
        return None
    via, user_id, agent_id = principal
    if via != 'session' or agent_id is not None or not isinstance(user_id, str) or not user_id:
        return None
    return user_id


def _enabled(users, user_id):
    user = users.get(user_id) if isinstance(users, dict) else None
    return user if isinstance(user, dict) and not user.get('disabled') else None


def _role(memberships, project_id, user_id):
    roles = memberships.get(project_id) if isinstance(memberships, dict) else None
    return roles.get(user_id) if isinstance(roles, dict) else None


def has_pm_standing(*, host_operator=False, principal=None, users=None, memberships=None, project_id=None,
                    link=None):
    """Whether the acting principal holds PM standing for the ops task's project, under ``link`` (a ``Link``)."""
    if host_operator is True:
        return True
    user_id = _verified_person(principal)
    if user_id is None:
        return False
    user = _enabled(users, user_id)
    if user is None:
        return False
    if user.get('superuser') is True:
        return True
    if not isinstance(link, Link):
        return False
    if link.state == LIVE:
        return any(_role(memberships, program, user_id) in COORDINATING for program in link.programs)
    if link.state == STANDALONE:
        return _role(memberships, project_id, user_id) == 'owner'
    return False


class StandingAuthors:
    """``author in StandingAuthors(...)``: whether a grant's stored author tuple holds PM standing NOW.

    Only a verified SESSION author counts (addendum item 1; decision .694). A credential author never counts through
    its issuer's user id, and a bare name never counts. Re-derived at read time, so a lost standing stops counting
    (decision .696-2, fail closed).
    """

    def __init__(self, *, users, memberships, project_id, link):
        self._users = users
        self._memberships = memberships
        self._project_id = project_id
        self._link = link

    def __contains__(self, author):
        return has_pm_standing(principal=author, users=self._users, memberships=self._memberships,
                               project_id=self._project_id, link=self._link)


def live_link(project_id, items_of, people_of, recorded_program_of=None):
    """The project's link state (page R3): ``Link(LIVE, (program,))``, ``Link(STANDALONE, ())`` or
    ``Link(INDETERMINATE, ())``.

    ``items_of(project)`` returns ``{key: item}`` and RAISES when unreadable. ``people_of(projects)`` returns
    ``(memberships, users)`` and raises when unreadable. ``recorded_program_of(project)`` returns the program id the
    area store recorded, or None when it never did, and raises when unreadable. When it is not supplied the area
    store is unknown, so a missing link is INDETERMINATE, never STANDALONE. Any exception is INDETERMINATE.
    """
    indeterminate = Link(INDETERMINATE, ())
    try:
        own_items = items_of(project_id)
        if not isinstance(own_items, dict):
            return indeterminate
        own = own_items.get(program_links.MEMBER_OF)
        if own is None:
            if recorded_program_of is None or recorded_program_of(project_id) is not None:
                return indeterminate
            return Link(STANDALONE, ())
        if not isinstance(own, dict) or not isinstance(own.get('record'), dict):
            return indeterminate
        program, _ = program_links.statement_lines(own['record'].get('statement'), 'Program')
        if not program or program == project_id:
            return indeterminate
        memberships, users = people_of({program, project_id})
        mine, _ = program_links.side_status(own, project_id, program, memberships, users)
        if mine != 'in':
            return indeterminate
        theirs_item = items_of(program).get('program.area.' + project_id)
        theirs, _ = program_links.side_status(theirs_item, program, project_id, memberships, users)
        if theirs != 'in':
            return indeterminate
        return Link(LIVE, (program,))
    except Exception:  # fail closed: an unreadable or malformed side is INDETERMINATE, never standalone
        return indeterminate
