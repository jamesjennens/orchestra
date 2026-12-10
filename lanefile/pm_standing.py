"""jjbp-j02.678 Q-R2-1 = kittrial-yncq Q1 ("PM authority"): who may create or revoke the
ops-task writer grant (PLAN-678-r7 7.1, `ops-task-writer-grant-v1`).

This is a LOCAL copy of the rule. S1 (kittrial-5bb.687.1, dispatch_board.has_pm_standing) implements the same
rule and is NOT on base 5f8c1714. When both land, swap these functions for S1's.

The rule, checked on the SERVER's identity, never on an actor a request names:
1. a listed host operator (admin.py on the server, review_workflow.listed_operator_actor) -- host route only;
2. a superuser: an enabled account with ``superuser`` true in the authority state;
3. the program's coordinator: an enabled account with ``owner`` or ``coordinator`` in the PROGRAM the project is
   LIVE-linked to. For a project with no live program link only ``owner`` of that project counts.

Pure: the caller reads the state and passes it in. The caller passes ``session_user_id`` only from a verified
web session, and ``host_operator=True`` only from the host route after the operator-list check. Never from a
request field. Agent and worker credentials are never passed here.
"""
import program_links

#: Program roles that count under rule 3 (the live program's coordinators).
COORDINATING = frozenset({'owner', 'coordinator'})


def _enabled(users, user_id):
    user = users.get(user_id) if isinstance(users, dict) and isinstance(user_id, str) else None
    return user if isinstance(user, dict) and not user.get('disabled') else None


def has_pm_standing(*, host_operator=False, session_user_id=None, users=None, memberships=None,
                    project_id=None, live_programs=()):
    """Whether the caller has PM standing for the ops task's project. See the module docstring for the rule.

    ``live_programs`` is the list of programs the project is LIVE-linked to (empty when none). With a live
    program, rule 3 looks at the program's roles only; the project's own roles do not count.
    """
    if host_operator is True:
        return True
    user = _enabled(users, session_user_id)
    if user is None:
        return False
    if user.get('superuser') is True:
        return True
    roles = memberships if isinstance(memberships, dict) else {}
    if live_programs:
        return any((roles.get(program) or {}).get(session_user_id) in COORDINATING for program in live_programs)
    return (roles.get(project_id) or {}).get(session_user_id) == 'owner'


class StandingAuthors:
    """``author in StandingAuthors(...)``: whether a grant comment's author holds PM standing NOW.

    Used as the admin-author collection for ``lanefile.grants.grant_active``. A grant made by someone whose
    standing is gone is not counted when read (fail closed). A host-operator author name is not a user id, so it
    is never counted here; host-route grants are therefore not admitted by the web reader (see REPORT).
    """

    def __init__(self, *, users, memberships, project_id, live_programs):
        self._users = users
        self._memberships = memberships
        self._project_id = project_id
        self._live_programs = tuple(live_programs)

    def __contains__(self, author):
        return has_pm_standing(session_user_id=author, users=self._users, memberships=self._memberships,
                               project_id=self._project_id, live_programs=self._live_programs)


def live_program_of(project_id, items_of, people_of):
    """The program ``project_id`` is LIVE-linked to, as ``[name]`` or ``[]`` (PROGRAM_DESIGN section 2.2).

    Live means both sides are ``in``: the project's ``program.member-of`` names the program, and the program's
    ``program.area.<project>`` names the project, each accepted by a person owner or a listed operator
    (program_links.side_status). ``items_of(project)`` returns ``{key: item}`` and ``people_of(projects)`` returns
    ``(memberships, users)``; any unreadable side means no link.
    """
    own = items_of(project_id).get(program_links.MEMBER_OF)
    record = (own or {}).get('record') or {}
    try:
        program = program_links.statement_lines(record.get('statement'), 'Program')[0]
    except ValueError:
        return []
    if not program or program == project_id:
        return []
    memberships, users = people_of({program, project_id})
    mine = program_links.side_status(own, project_id, program, memberships, users)[0]
    theirs = program_links.side_status(items_of(program).get('program.area.' + project_id), program,
                                       project_id, memberships, users)[0]
    return [program] if mine == 'in' and theirs == 'in' else []
