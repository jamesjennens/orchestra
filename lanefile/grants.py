"""The ops_task writer grant (jjbp-j02.678 PLAN-678-r7 7.1, r7 MUST 3).

grant_active reads the grant and revoke comments on the task and answers whether the writer's
identity tuple holds an active grant. create_grant and revoke_grant are STUBS: the PM and the
installation admin definitions are QUESTIONS-678-build-r2 Q-R2-1, not yet answered.
"""
from lane_file_policy import identity_tuple

PREFIX = "Kind: ops-task-writer-grant-v1\n"


def canonical_grant(action, principal, *, reason, actor, written_at):
    import json
    body = {"action": action, "principal": list(identity_tuple(principal)), "reason": reason,
            "actor": actor, "written_at": written_at}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _parse(text):
    import json
    try:
        body = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict) or set(body) != {"action", "principal", "reason", "actor", "written_at"}:
        return None
    if body["action"] not in ("grant", "revoke"):
        return None
    principal = body["principal"]
    if not isinstance(principal, list) or len(principal) != 3:
        return None
    via, user_id, agent_id = principal
    if via == "credential" and not (isinstance(agent_id, str) and agent_id):
        return None
    if via == "session" and agent_id is not None:
        return None
    if via not in ("credential", "session") or not isinstance(user_id, str) or not user_id:
        return None
    return {"action": body["action"], "tuple": (via, user_id, agent_id)}


def grant_active(comments, principal, admin_actors):
    """True when the latest grant or revoke for this writer's tuple is a grant. Comments from non-admin authors,
    and malformed bodies, do not count (fail closed)."""
    wanted = identity_tuple(principal)
    latest = None
    for comment in sorted(comments, key=lambda c: c["native_order"]):
        body = comment["body"]
        if not body.startswith(PREFIX) or comment["author"] not in admin_actors:
            continue
        parsed = _parse(body[len(PREFIX):])
        if parsed is None or parsed["tuple"] != wanted:
            continue
        latest = parsed["action"]
    return latest == "grant"


def create_grant(principal, *, reason, actor):
    raise NotImplementedError("create_grant: STUB until QUESTIONS-678-build-r2 Q-R2-1 (PM standing, installation admin) is answered")


def revoke_grant(principal, *, reason, actor):
    raise NotImplementedError("revoke_grant: STUB until QUESTIONS-678-build-r2 Q-R2-1 (PM standing, installation admin) is answered")
