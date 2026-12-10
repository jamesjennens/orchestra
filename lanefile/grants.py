"""The ops_task writer grant (jjbp-j02.678 PLAN-678-r7 7.1, r7 MUST 3).

grant_active reads the grant and revoke comments on the task and answers whether the writer's identity tuple holds
an active grant. Round 3 (addendum item 1): each record stores its AUTHOR as the verified 7yem tuple
(via, user_id, agent_id) of the admin who wrote it, and counts only when that tuple is in the admin collection
(lanefile.pm_standing.StandingAuthors). The comment's recorded author label must equal the record's actor label.
create_grant and revoke_grant are STUBS until decision kittrial-5bb.696 and the S1 authority page land.
"""
from lane_file_policy import identity_tuple

PREFIX = "Kind: ops-task-writer-grant-v1\n"
FIELDS = {"action", "principal", "reason", "actor", "author", "written_at"}


def canonical_grant(action, principal, *, reason, actor, author, written_at):
    """The record body. ``author`` is the verified tuple of the admin who writes it; ``actor`` is its label."""
    import json
    via, user_id, agent_id = author
    author_map = {"via": via, "user_id": user_id, "agent_id": agent_id}
    body = {"action": action, "principal": list(identity_tuple(principal)), "reason": reason,
            "actor": actor, "author": list(identity_tuple(author_map)), "written_at": written_at}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _tuple(value):
    """A (via, user_id, agent_id) tuple from a JSON list, or None when malformed (fail closed)."""
    if not isinstance(value, list) or len(value) != 3:
        return None
    via, user_id, agent_id = value
    if via == "credential" and not (isinstance(agent_id, str) and agent_id):
        return None
    if via == "session" and agent_id is not None:
        return None
    if via not in ("credential", "session") or not isinstance(user_id, str) or not user_id:
        return None
    return (via, user_id, agent_id)


def _parse(text):
    import json
    try:
        body = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict) or set(body) != FIELDS:
        return None
    if body["action"] not in ("grant", "revoke") or not isinstance(body["actor"], str):
        return None
    tuple_ = _tuple(body["principal"])
    author = _tuple(body["author"])
    if tuple_ is None or author is None:
        return None
    return {"action": body["action"], "tuple": tuple_, "actor": body["actor"], "author": author}


def grant_active(comments, principal, admin_actors):
    """True when the latest grant or revoke for this writer's tuple is a grant. A record counts only when its
    comment's author label equals the record's actor AND its stored author tuple is in ``admin_actors`` (verified
    admins, StandingAuthors). Anything else is ignored, and malformed bodies are ignored (fail closed)."""
    wanted = identity_tuple(principal)
    latest = None
    for comment in sorted(comments, key=lambda c: c["native_order"]):
        body = comment["body"]
        if not body.startswith(PREFIX):
            continue
        parsed = _parse(body[len(PREFIX):])
        if parsed is None or parsed["tuple"] != wanted:
            continue
        if comment["author"] != parsed["actor"] or parsed["author"] not in admin_actors:
            continue
        latest = parsed["action"]
    return latest == "grant"


def create_grant(principal, *, reason, actor):
    raise NotImplementedError("create_grant: STUB until decision kittrial-5bb.696 and the S1 authority page land (Q-R2-1)")


def revoke_grant(principal, *, reason, actor):
    raise NotImplementedError("revoke_grant: STUB until decision kittrial-5bb.696 and the S1 authority page land (Q-R2-1)")
