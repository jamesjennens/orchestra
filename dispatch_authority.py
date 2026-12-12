"""Single shared authority derivation module for S1 (kittrial-5bb.687.1).

Implements AUTHORITY-MODEL-687s1.md v3.2 (Principals P1-P7, §2 Standing table,
Rules R1-R12, E1-E9, Q1-Q8, decisions .694, .698, .699, .701).

Library-only module (no __main__ block, no fcntl, import-safe on POSIX and Windows).
Used by BOTH backends (canonical endpoint.py / work.py / review_workflow.py /
review_recommendations.py / dispatch_board.py / dispatch_pairing.py AND
in-process http_service.py).
"""
from dataclasses import dataclass
import os
from pathlib import Path
import time
from typing import Optional

import dispatch_pairing
from dispatch_pairing import PairingRefusal
import recovery

VIA_SSH_ENV = 'ORCHESTRA_VIA_SSH'
R3_STATES = ('LIVE', 'STANDALONE', 'RETIRED', 'INDETERMINATE')
VALID_ROUTE_KINDS = frozenset({
    ('web', 'session'),
    ('web', 'credential'),
    ('ssh', 'key'),
    ('host', 'host'),
    ('admin', 'admin'),
})

PARTY_OPERATOR = ('operator',)
PARTY_UNKNOWN = ('unknown',)


@dataclass(frozen=True)
class Principal:
    """Verified server-side principal identity (AUTHORITY-MODEL-687s1.md §1, R4)."""

    route: str                          # 'web' | 'ssh' | 'host' | 'admin'
    kind: str                           # 'session' | 'credential' | 'key' | 'host' | 'admin'
    verified_id: Optional[str]          # P1 user_id, P2 agent_id/cred_id, P3 key_principal, P4 None, P5/P7 actor
    actor: Optional[str]                # actor string carried on the request
    user_id: Optional[str] = None       # P1 own user_id; P2 ISSUER user_id (never adds standing!)
    agent_id: Optional[str] = None      # P2 own agent_id
    credential_id: Optional[str] = None  # P2 own credential_id
    key_principal: Optional[str] = None  # P3 verified key_principal (only when owners[actor] == key_principal)
    key_projects: Optional[frozenset] = None  # P3/P4 key_projects (None = unrestricted)
    verified: bool = False

    @property
    def is_p1(self):
        return self.kind == 'session' and bool(self.verified) and bool(self.user_id)

    @property
    def is_p2(self):
        return self.kind == 'credential' and bool(self.verified)

    @property
    def is_p3(self):
        return self.kind == 'key' and bool(self.verified) and bool(self.key_principal)

    @property
    def is_p4(self):
        return self.kind == 'key' and (not self.verified or not self.key_principal)

    @property
    def is_p5(self):
        return self.kind == 'host' and bool(self.verified)

    @property
    def is_p7(self):
        return self.kind == 'admin' and bool(self.verified)


def is_via_ssh(via_ssh=None, key_projects=None, key_principal=None):
    """Whether this invocation arrived over SSH (kittrial-xugj, §1)."""
    if via_ssh is not None:
        return bool(via_ssh) or key_projects is not None or key_principal is not None
    return bool(os.environ.get(VIA_SSH_ENV)) or key_projects is not None or key_principal is not None


def check_route_exclusivity(*, authority_config=None, via_ssh=None, key_projects=None, key_principal=None):
    """§1 Exactly one principal row: SSH marker/key flags may NEVER combine with web authority_config."""
    if authority_config is not None and is_via_ssh(via_ssh, key_projects, key_principal):
        raise PairingRefusal(
            'Conflicting route evidence: SSH marker/key flags cannot be combined with web authority_config.',
            status=403, code='conflicting_route',
        )


def normalize_operators(operators):
    """Normalize operator allowlist into a frozenset of exact names (never raises on empty)."""
    if operators is None:
        return frozenset()
    if isinstance(operators, str):
        return recovery.configured_operators(operators)
    names = tuple(operators)
    return frozenset(name for name in recovery.configured_operators(names) if name in names)


def normalize_web_operators(web_operators):
    """Normalize explicit web_operators list of P1 user ids (Q1: empty by default, no name matching)."""
    if not web_operators or isinstance(web_operators, str):
        return frozenset()
    out = set()
    for item in web_operators:
        if isinstance(item, str) and item.strip() == item and item:
            out.add(item)
    return frozenset(out)


def configured_web_operators(root, *, strict=False):
    """Read host-written `web_operators` user-id list from deployment.private.json (Q1, E8, R5).

    Empty by default. If deployment.private.json cannot be read or `web_operators` is malformed:
    - when strict=True: raises PairingRefusal(status=503, code='operators_unreadable') (R5);
    - when strict=False: returns frozenset() (counts nobody, R5).
    """
    if root is None:
        return frozenset()
    marker = Path(root) / 'deployment.private.json'
    try:
        if marker.is_symlink():
            raise ValueError('deployment.private.json must not be a symlink')
        if not marker.exists():
            return frozenset()
        from admin import deployment_document
        doc = deployment_document(marker)
        raw = doc.get('web_operators')
        if raw is None:
            return frozenset()
        if not isinstance(raw, list) or any(not isinstance(u, str) or not u.strip() or u != u.strip() for u in raw):
            raise ValueError('deployment.private.json web_operators must be a list of user id strings')
        return frozenset(raw)
    except Exception as err:
        if strict:
            raise PairingRefusal(
                'Pairing refused: deployment.private.json web_operators cannot be verified (%s)' % err,
                status=503, code='operators_unreadable',
            ) from None
        return frozenset()


def _verify_web_identity(authority_state, descriptor, *, now=None, raw_now=None):
    """Verify live session or credential liveness against authority_state (C11, C10, R2).

    Returns (ok, via, info_dict). Enforces session revocation/expiry, user disabled,
    credential existence/revocation/expiry, issuer disabled, and agent enabled.
    """
    if not isinstance(authority_state, dict) or not isinstance(descriptor, dict):
        return False, None, {}
    import http_authority
    moment = descriptor.get('now') if descriptor.get('now') is not None else (
        now if now is not None else time.time()
    )
    via = descriptor.get('via')
    uid = descriptor.get('user_id') if isinstance(descriptor.get('user_id'), str) else None
    if via == 'session':
        if not uid:
            return False, 'session', {}
        sh = descriptor.get('session_hash')
        sessions = authority_state.get('sessions')
        if not isinstance(sh, str) or not sh or not isinstance(sessions, dict):
            return False, 'session', {}
        session = sessions.get(sh)
        if not isinstance(session, dict) or session.get('revoked'):
            return False, 'session', {}
        abs_exp = session.get('absolute_expires', 0)
        idle_exp = session.get('idle_expires', 0)
        if (type(abs_exp) is bool or not isinstance(abs_exp, (int, float)) or abs_exp <= moment
                or type(idle_exp) is bool or not isinstance(idle_exp, (int, float)) or idle_exp <= moment):
            return False, 'session', {}
        if session.get('user_id') != uid:
            return False, 'session', {}
        user = _user_record(authority_state, uid)
        if user is None:
            return False, 'session', {}
        return True, 'session', {'user_id': uid}
    if via == 'credential':
        cred_id = descriptor.get('credential_id') if isinstance(descriptor.get('credential_id'), str) else None
        creds = authority_state.get('credentials')
        if not cred_id or not isinstance(creds, dict) or cred_id not in creds:
            return False, 'credential', {}
        cred = creds[cred_id]
        if not isinstance(cred, dict) or cred.get('revoked'):
            return False, 'credential', {}
        agent_id = cred.get('agent_id') if isinstance(cred.get('agent_id'), str) else None
        rnow = descriptor.get('raw_now') if 'raw_now' in descriptor else (raw_now if raw_now is not None else time.time())
        if agent_id:
            if http_authority.agent_credential_expired(cred, moment, rnow):
                return False, 'credential', {}
            agents = authority_state.get('agents')
            agent = agents.get(agent_id) if isinstance(agents, dict) else None
            if not isinstance(agent, dict) or not agent.get('enabled'):
                return False, 'credential', {}
        else:
            if (http_authority.credential_stored_expired(cred, moment)
                    or http_authority.credential_age_expired(cred, moment)):
                return False, 'credential', {}
        issuer_uid = cred.get('user_id') if isinstance(cred.get('user_id'), str) else None
        if not issuer_uid or _user_record(authority_state, issuer_uid) is None:
            return False, 'credential', {}
        return True, 'credential', {
            'user_id': issuer_uid,
            'agent_id': agent_id,
            'credential_id': cred_id,
            'actor': cred.get('actor') if isinstance(cred.get('actor'), str) else None,
        }
    return False, None, {}


def verify_web_actor_binding(authority_config, request):
    """Fail-fast web actor-head binding check for S1 board actions (consolidates endpoint.py:2307-2327).

    Verifies live session/credential liveness and that the http actor id matches the descriptor's
    user_id or agent_id without requiring direct area CAP_READ/CAP_COORDINATE first (so Q1 web_operators
    and Q2 LIVE program PMs reach decide_authority under lock). Grants NO standing on its own.
    Returns None when valid, or an endpoint error envelope dict (returncode=126) on refusal.
    """
    import http_authority as _ha_db
    _head_db = _ha_db.http_actor_id(request.get('actor'))
    if _head_db is None:
        return None
    _auth_db = request.get('authority')
    if not isinstance(_auth_db, dict):
        return {'returncode': 126, 'stdout': '', 'stderr': 'Live authority descriptor required\n', 'authority_status': 401}
    _desc_db = {k: v for k, v in _auth_db.items() if k not in ('store', 'lock')}
    try:
        _st_db = _ha_db.read_state(authority_config.store)
    except _ha_db.AuthorityDenied as _den_db:
        return {'returncode': 126, 'stdout': '', 'stderr': '%s\n' % _den_db.message, 'authority_status': _den_db.status}
    _ok_id, _, _info_db = _verify_web_identity(_st_db, _desc_db)
    if not _ok_id:
        return {'returncode': 126, 'stdout': '', 'stderr': 'Authentication is no longer valid\n', 'authority_status': 401}
    _allowed_db = {_info_db.get('user_id')}
    if _info_db.get('agent_id'):
        _allowed_db.add(_info_db['agent_id'])
    if _head_db not in _allowed_db:
        return {
            'returncode': 126, 'stdout': '',
            'stderr': 'The actor is not the account or agent the live-authority descriptor names\n',
            'authority_status': 403,
        }
    return None


def verify_inprocess_principal_live(principal, authority_state, *, now=None, raw_now=None):
    """Verify an in-process http_auth.Principal's live session/credential under lock (C11)."""
    if principal is None or not isinstance(authority_state, dict):
        return False
    via = getattr(principal, 'via', None)
    moment = now if now is not None else time.time()
    rnow = raw_now if raw_now is not None else moment
    if via == 'session':
        uid = getattr(principal, 'user_id', None)
        if not isinstance(uid, str) or not uid or _user_record(authority_state, uid) is None:
            return False
        sh = getattr(principal, 'session_hash', None)
        if isinstance(sh, str) and sh:
            sessions = authority_state.get('sessions')
            if not isinstance(sessions, dict) or sh not in sessions:
                return False
            ok, _, _ = _verify_web_identity(
                authority_state, {'via': 'session', 'user_id': uid, 'session_hash': sh, 'now': moment},
                now=moment, raw_now=rnow,
            )
            return ok
        return True
    if via == 'credential':
        cred_id = getattr(principal, 'credential_id', None)
        if isinstance(cred_id, str) and cred_id:
            ok, _, _ = _verify_web_identity(
                authority_state, {'via': 'credential', 'credential_id': cred_id, 'now': moment, 'raw_now': rnow},
                now=moment, raw_now=rnow,
            )
            return ok
        uid = getattr(principal, 'user_id', None)
        agent_id = getattr(principal, 'agent_id', None)
        if not isinstance(uid, str) or _user_record(authority_state, uid) is None:
            return False
        if isinstance(agent_id, str) and agent_id:
            agents = authority_state.get('agents')
            agent = agents.get(agent_id) if isinstance(agents, dict) else None
            if not isinstance(agent, dict) or not agent.get('enabled'):
                return False
        return True
    return False


def resolve_endpoint_principal(
    *,
    actor=None,
    project=None,
    authority_config=None,
    request=None,
    authority_state=None,
    via_ssh=None,
    key_projects=None,
    key_principal=None,
    owners=None,
    owners_loader=None,
    capability=None,
    fallback_uid=None,
    verify_project_capability=True,
):
    """Resolve the server-verified Principal for a canonical endpoint call (§1, R1, R4).

    Never reads request['authority'] when authority_config is None.
    When verify_project_capability=False (C11: dispatch-board/board S1 boundary where
    dispatch_authority enforces Q1/Q2 target-scoped standing), verifies live session/credential
    identity via _verify_web_identity without requiring direct area CAP_COORDINATE first.
    """
    check_route_exclusivity(
        authority_config=authority_config,
        via_ssh=via_ssh,
        key_projects=key_projects,
        key_principal=key_principal,
    )
    if authority_config is not None:
        import http_authority
        auth_desc = request.get('authority') if isinstance(request, dict) and isinstance(request.get('authority'), dict) else None
        if auth_desc is None:
            # Backward-compat for direct internal Python calls that already verified a P1 uid
            if isinstance(fallback_uid, str) and fallback_uid:
                return Principal(
                    route='web', kind='session', verified_id=fallback_uid,
                    actor=actor or fallback_uid, user_id=fallback_uid, verified=True,
                )
            return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
        if project is not None and auth_desc.get('project') not in (None, project):
            return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
        st = authority_state
        if st is None:
            try:
                st = http_authority.read_state(authority_config.store)
            except Exception as err:
                raise PairingRefusal(
                    'Pairing refused: authority state cannot be verified (%s)' % err,
                    status=503, code='authority_unreadable',
                ) from None
        descriptor = {k: v for k, v in auth_desc.items() if k not in ('store', 'lock')}
        if capability is not None:
            descriptor = dict(descriptor, capability=capability)
            if project is not None:
                descriptor['project'] = project
        if verify_project_capability or capability is not None:
            try:
                http_authority.decide(st, descriptor)
            except (http_authority.AuthorityDenied, ValueError, OSError):
                return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
        else:
            if project is not None and project not in (st.get('projects') or {}):
                return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
            ok_id, _, _ = _verify_web_identity(st, descriptor)
            if not ok_id:
                via_fail = auth_desc.get('via')
                return Principal(
                    route='web',
                    kind=('credential' if via_fail == 'credential' else 'session'),
                    verified_id=None, actor=actor, verified=False,
                )
        via = auth_desc.get('via')
        if via == 'session':
            uid = auth_desc.get('user_id') if isinstance(auth_desc.get('user_id'), str) else None
            users = st.get('users') if isinstance(st, dict) else {}
            u = users.get(uid) if isinstance(users, dict) and uid else None
            if not isinstance(u, dict) or u.get('disabled'):
                return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
            return Principal(
                route='web', kind='session', verified_id=uid,
                actor=actor or uid, user_id=uid, verified=True,
            )
        if via == 'credential':
            cred_id = auth_desc.get('credential_id') if isinstance(auth_desc.get('credential_id'), str) else None
            creds = st.get('credentials') if isinstance(st, dict) else {}
            cred = creds.get(cred_id) if isinstance(creds, dict) and cred_id else None
            if not isinstance(cred, dict) or cred.get('revoked'):
                return Principal(route='web', kind='credential', verified_id=None, actor=actor, verified=False)
            issuer_uid = cred.get('user_id') if isinstance(cred.get('user_id'), str) else None
            agent_id = cred.get('agent_id') if isinstance(cred.get('agent_id'), str) else None
            cred_actor = cred.get('actor') if isinstance(cred.get('actor'), str) else actor
            vid = agent_id or cred_actor or cred_id
            return Principal(
                route='web', kind='credential', verified_id=vid,
                actor=actor or cred_actor, user_id=issuer_uid,
                agent_id=agent_id, credential_id=cred_id, verified=True,
            )
        return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)

    kp_set = frozenset(key_projects) if key_projects is not None else None
    if is_via_ssh(via_ssh, key_projects, key_principal):
        if key_principal is not None:
            owned = owners
            if owned is None and callable(owners_loader):
                try:
                    owned = owners_loader()
                except Exception as err:
                    raise PairingRefusal(
                        'Pairing refused: session owners map cannot be verified (%s)' % err,
                        status=503, code='owners_unreadable',
                    ) from None
            if isinstance(owned, dict) and isinstance(actor, str) and actor and owned.get(actor) == key_principal:
                return Principal(
                    route='ssh', kind='key', verified_id=key_principal,
                    actor=actor, key_principal=key_principal, key_projects=kp_set, verified=True,
                )
        return Principal(
            route='ssh', kind='key', verified_id=None,
            actor=actor, key_principal=None, key_projects=kp_set, verified=False,
        )

    return Principal(
        route='host', kind='host', verified_id=(actor if isinstance(actor, str) and actor else None),
        actor=actor, verified=bool(isinstance(actor, str) and actor),
    )


def resolve_inprocess_principal(principal, *, authority_state=None):
    """Convert http_auth.Principal (P6) into Principal preserving exact kind (P1 vs P2)."""
    if isinstance(principal, Principal):
        return principal
    if principal is None:
        return Principal(route='web', kind='session', verified_id=None, actor=None, verified=False)
    via = getattr(principal, 'via', None)
    uid = getattr(principal, 'user_id', None)
    actor = getattr(principal, 'actor', None) or uid
    agent_id = getattr(principal, 'agent_id', None)
    cred_id = getattr(principal, 'credential_id', None)
    if via == 'session':
        if not isinstance(uid, str) or not uid:
            return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
        if isinstance(authority_state, dict):
            users = authority_state.get('users') or {}
            u = users.get(uid) if isinstance(users, dict) else None
            if isinstance(u, dict) and u.get('disabled'):
                return Principal(route='web', kind='session', verified_id=None, actor=actor, verified=False)
        return Principal(
            route='web', kind='session', verified_id=uid,
            actor=actor, user_id=uid, verified=True,
        )
    if via == 'credential':
        if isinstance(authority_state, dict) and isinstance(cred_id, str) and cred_id:
            creds = authority_state.get('credentials') or {}
            cred = creds.get(cred_id) if isinstance(creds, dict) else None
            if isinstance(cred, dict):
                if cred.get('revoked'):
                    return Principal(route='web', kind='credential', verified_id=None, actor=actor, verified=False)
                if not agent_id and isinstance(cred.get('agent_id'), str):
                    agent_id = cred['agent_id']
                if not uid and isinstance(cred.get('user_id'), str):
                    uid = cred['user_id']
        vid = agent_id or cred_id or actor
        return Principal(
            route='web', kind='credential', verified_id=vid,
            actor=actor, user_id=uid, agent_id=agent_id, credential_id=cred_id,
            verified=bool(vid),
        )
    return Principal(route='web', kind='credential', verified_id=None, actor=actor, verified=False)


def principal_from_dispatch_context(dctx, *, actor=None):
    """Extract verified Principal from a dispatch_context dict (R4, R9 fail closed)."""
    if not isinstance(dctx, dict):
        return None
    p = dctx.get('principal')
    if isinstance(p, Principal):
        return p
    if dctx.get('web_verified_author') is True:
        uid = dctx.get('uid') or actor
        if isinstance(uid, str) and uid:
            return Principal(route='web', kind='session', verified_id=uid, actor=actor or uid, user_id=uid, verified=True)
    vkp = dctx.get('verified_key_principal')
    if isinstance(vkp, str) and vkp:
        return Principal(route='ssh', kind='key', verified_id=vkp, actor=actor, key_principal=vkp, verified=True)
    if dctx.get('via_ssh') is True:
        return Principal(route='ssh', kind='key', verified_id=None, actor=actor, key_principal=None, verified=False)
    return None


def _user_record(authority_state, user_id):
    if not isinstance(authority_state, dict) or not isinstance(user_id, str) or not user_id:
        return None
    users = authority_state.get('users')
    if not isinstance(users, dict):
        return None
    u = users.get(user_id)
    if not isinstance(u, dict) or u.get('disabled'):
        return None
    return u


def _credential_record_live(authority_state, cred_id, *, expected_agent_id=None, expected_user_id=None, now=None):
    """Verify a credential entry exists in authority_state, is not revoked, and is not expired (C10)."""
    if not isinstance(authority_state, dict) or not isinstance(cred_id, str) or not cred_id:
        return False
    creds = authority_state.get('credentials')
    if not isinstance(creds, dict) or cred_id not in creds:
        return False
    cred = creds[cred_id]
    if not isinstance(cred, dict) or cred.get('revoked'):
        return False
    if expected_agent_id is not None and cred.get('agent_id') != expected_agent_id:
        return False
    if expected_user_id is not None and cred.get('user_id') != expected_user_id:
        return False
    import http_authority
    moment = now if now is not None else time.time()
    if cred.get('agent_id'):
        if http_authority.agent_credential_expired(cred, moment, moment):
            return False
    else:
        if (http_authority.credential_stored_expired(cred, moment)
                or http_authority.credential_age_expired(cred, moment)):
            return False
    return True


def _credential_holds_live_coord_grant(authority_state, project_id, principal, *, now=None):
    """R2 / C10: whether P2 credential holds its OWN live CAP_COORDINATE grant in project_id."""
    if not isinstance(authority_state, dict) or not project_id or principal is None:
        return False
    if not principal.is_p2 or not principal.agent_id:
        return False
    agents = authority_state.get('agents')
    agent = agents.get(principal.agent_id) if isinstance(agents, dict) else None
    if not isinstance(agent, dict) or not agent.get('enabled'):
        return False
    if project_id not in (agent.get('projects') or ()):
        return False
    owner_uid = agent.get('owner')
    owner = _user_record(authority_state, owner_uid)
    if owner is None:
        return False
    # C10: when credential_id is carried, the live credential record MUST exist, not be revoked, and not be expired!
    if principal.credential_id:
        if not _credential_record_live(
            authority_state, principal.credential_id,
            expected_agent_id=principal.agent_id, expected_user_id=owner_uid, now=now,
        ):
            return False
    # Agent's account must still hold CAP_COORDINATE in project_id (issuer bounds its grants)
    if not owner.get('superuser'):
        members = (authority_state.get('memberships') or {}).get(project_id)
        if not isinstance(members, dict) or members.get(owner_uid) not in ('owner', 'coordinator'):
            return False
    import http_authority
    grant = http_authority.coordinator_grant(authority_state, project_id, principal.agent_id)
    if grant is None:
        return False
    return bool(http_authority.grant_issuer_holds(authority_state, project_id, grant))


def has_operator_standing(
    principal,
    *,
    target_project=None,
    operators=None,
    web_operators=None,
    owners=None,
    authority_state=None,
):
    """§2 Operator row: P5 listed; P7; P3 operator key owning actor (per target_project Q4);
    P1 on explicit web_operators list (Q1). NEVER P2, NEVER P4, NEVER by name alone."""
    if principal is None or not principal.verified:
        return False
    if principal.kind == 'admin':
        return True
    if principal.kind == 'credential':
        return False
    if principal.kind == 'session':
        if not principal.user_id:
            return False
        wops = normalize_web_operators(web_operators)
        if principal.user_id not in wops:
            return False
        if isinstance(authority_state, dict):
            return _user_record(authority_state, principal.user_id) is not None
        return True
    if principal.kind == 'key':
        if not principal.key_principal or not principal.actor:
            return False
        if target_project is not None and principal.key_projects is not None:
            if target_project not in principal.key_projects:
                return False
        if not isinstance(owners, dict) or owners.get(principal.actor) != principal.key_principal:
            return False
        ops = normalize_operators(operators)
        if not ops:
            return False
        from review_workflow import listed_operator_actor
        return bool(listed_operator_actor(principal.actor, ops, owners))
    if principal.kind == 'host':
        if not principal.actor:
            return False
        ops = normalize_operators(operators)
        if not ops:
            return False
        from review_workflow import listed_operator_actor
        return bool(listed_operator_actor(principal.actor, ops, owners))
    return False


def approve_operator_allowed(
    actor, *, dispatch_context=None, operators=None, owners=None, target_project=None,
    allow_unscoped_host=False,
):
    """Single shared operator check for coordinator_writes approval (R5-04, R4, R9, C07, §2 Operator).

    Fails closed (returns False) when dispatch_context carries no verified principal.
    Only explicit allow_unscoped_host=True (for pre-S1 direct host library calls without
    dispatch_context and without ORCHESTRA_VIA_SSH) derives a host principal from actor.
    """
    dctx = dispatch_context if isinstance(dispatch_context, dict) else None
    princ = principal_from_dispatch_context(dctx, actor=actor) if dctx is not None else None
    if princ is None:
        if dctx is not None:
            return False
        if not allow_unscoped_host or os.environ.get(VIA_SSH_ENV):
            return False
        princ = Principal(route='host', kind='host', verified_id=actor, actor=actor, verified=bool(actor))
    if has_operator_standing(
        princ,
        target_project=target_project,
        operators=operators,
        web_operators=dctx.get('web_operators') if isinstance(dctx, dict) else None,
        owners=None,
        authority_state=dctx.get('authority_state') if isinstance(dctx, dict) else None,
    ):
        return True
    owners_resolved = owners
    if callable(owners_resolved):
        from review_workflow import owner_map
        owners_resolved = owner_map(owners_resolved)
    if owners_resolved is None and isinstance(dctx, dict):
        owners_resolved = dctx.get('owners')
    return has_operator_standing(
        princ,
        target_project=target_project,
        operators=operators,
        web_operators=dctx.get('web_operators') if isinstance(dctx, dict) else None,
        owners=owners_resolved,
        authority_state=dctx.get('authority_state') if isinstance(dctx, dict) else None,
    )


def has_pm_standing(
    principal,
    *,
    area_project=None,
    linked_program=None,
    r3_state=None,
    target_project=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """§2 PM row (R2, R3, Q4, Q5, Q8):
    - Operator (for target_project, Q4) in any R3 state
    - P1 superuser (enabled) in any R3 state
    - In INDETERMINATE or RETIRED: ONLY superuser and Operator (Q5)
    - In LIVE: acting principal's OWN live CAP_COORDINATE in linked_program (P1 or P2 own grant)
    - In STANDALONE: P1 area owner ONLY (Q8).
    """
    if principal is None or not principal.verified or principal.is_p4:
        return False
    eff_target = target_project if target_project is not None else (
        linked_program if r3_state == 'LIVE' and linked_program else area_project
    )
    if has_operator_standing(
        principal, target_project=eff_target, operators=operators,
        web_operators=web_operators, owners=owners, authority_state=authority_state,
    ):
        return True
    if principal.kind == 'session':
        u = _user_record(authority_state, principal.user_id)
        if u is not None and u.get('superuser'):
            return True
    if r3_state in ('INDETERMINATE', 'RETIRED') or r3_state not in R3_STATES:
        return False
    if r3_state == 'LIVE':
        if not linked_program:
            return False
        if principal.kind == 'session':
            u = _user_record(authority_state, principal.user_id)
            if u is None:
                return False
            prog_members = (authority_state.get('memberships') or {}).get(linked_program)
            return isinstance(prog_members, dict) and prog_members.get(principal.user_id) in ('owner', 'coordinator')
        if principal.kind == 'credential':
            return _credential_holds_live_coord_grant(authority_state, linked_program, principal)
        return False
    if r3_state == 'STANDALONE':
        if not area_project or linked_program is not None:
            return False
        if principal.kind == 'session':
            u = _user_record(authority_state, principal.user_id)
            if u is None:
                return False
            area_members = (authority_state.get('memberships') or {}).get(area_project)
            return isinstance(area_members, dict) and area_members.get(principal.user_id) == 'owner'
        return False
    return False


def has_area_coordinator_standing(
    principal,
    *,
    area_project,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    include_live_pm=True,
):
    """§2 Area coordinator row (Q2, [A]):
    own verified CAP_COORDINATE in area (P1, or P2's own grant); an Operator;
    or (when include_live_pm=True) a LIVE PM (Q2).
    """
    if principal is None or not principal.verified or principal.is_p4 or not area_project:
        return False
    if has_operator_standing(
        principal, target_project=area_project, operators=operators,
        web_operators=web_operators, owners=owners, authority_state=authority_state,
    ):
        return True
    if principal.kind == 'session':
        u = _user_record(authority_state, principal.user_id)
        if u is not None:
            if u.get('superuser'):
                return True
            area_members = (authority_state.get('memberships') or {}).get(area_project)
            if isinstance(area_members, dict) and area_members.get(principal.user_id) in ('owner', 'coordinator'):
                return True
    elif principal.kind == 'credential':
        if _credential_holds_live_coord_grant(authority_state, area_project, principal):
            return True
    if include_live_pm and r3_state == 'LIVE' and linked_program:
        if has_pm_standing(
            principal, area_project=area_project, linked_program=linked_program,
            r3_state='LIVE', target_project=linked_program,
            authority_state=authority_state, operators=operators,
            web_operators=web_operators, owners=owners,
        ):
            return True
    return False


def is_verified_contributor(principal):
    """§2 Verified builder (Finding 1, Q3): P1, P3 owning actor, or P5; NEVER P2, NEVER P4."""
    if principal is None or not principal.verified:
        return False
    return principal.kind in ('session', 'key', 'host') and not principal.is_p4


def has_build_attribution_writer_standing(
    principal,
    *,
    area_project,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """§2 Build-attribution writer (E3, Q3): area coordinator or PM as P1, P3 or P5; NEVER credential."""
    if principal is None or not principal.verified or principal.kind not in ('session', 'key', 'host') or principal.is_p4:
        return False
    if has_area_coordinator_standing(
        principal, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, authority_state=authority_state,
        operators=operators, web_operators=web_operators, owners=owners,
    ):
        return True
    return has_pm_standing(
        principal, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, target_project=area_project,
        authority_state=authority_state, operators=operators,
        web_operators=web_operators, owners=owners,
    )


def derive_author_verified(principal, reviewer_lane):
    """§2 Verified review author (.694 item 1, R5-03, R8, R9):
    P1 session (whose actor is the registered reviewer lane), or P3 with key_principal == 'lane:<reviewer_lane>'.
    NEVER P2, NEVER P4, NEVER P5. Default False (R9).
    """
    if principal is None or not principal.verified or not isinstance(reviewer_lane, str) or not reviewer_lane:
        return False
    if principal.kind == 'session' and bool(principal.user_id):
        return True
    if principal.kind == 'key' and principal.key_principal == ('lane:' + reviewer_lane):
        return True
    return False


def has_review_attribution_writer_standing(
    principal,
    *,
    is_shared_lane,
    area_project,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """§2 Review-attribution writer (Q3, [A]):
    exact lane owner (area's own coordinator for local lane, PM for shared lane) as P1, P3 or P5;
    NEVER a credential (Q3); LIVE PM does NOT write for area-local lane ([A]).
    """
    if principal is None or not principal.verified or principal.kind not in ('session', 'key', 'host') or principal.is_p4:
        return False
    if is_shared_lane:
        return has_pm_standing(
            principal, area_project=area_project, linked_program=linked_program,
            r3_state=r3_state, target_project=linked_program or area_project,
            authority_state=authority_state, operators=operators,
            web_operators=web_operators, owners=owners,
        )
    return has_area_coordinator_standing(
        principal, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, authority_state=authority_state,
        operators=operators, web_operators=web_operators, owners=owners,
        include_live_pm=False,
    )


def derive_board_read_scope(
    principal,
    *,
    board_active,
    area_project,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    requested_scope=None,
):
    """§2 Board reader 'all' (Q7, R5-04):
    - P4 on an active board: REFUSED (403); on inactive board: 'own' (never 'all').
    - Operator, PM, or Area coordinator: 'all' (narrowable to 'own' by requested_scope).
    - Everyone else: 'own'.
    """
    if principal is None or principal.is_p4:
        if board_active:
            raise PairingRefusal(
                'Board read refused: unverified SSH key (P4) may not read an active dispatch board; '
                'enable bound_keys_only and use a principal-bound key.',
                status=403, code='forbidden',
            )
        return 'own'
    if requested_scope == 'own':
        return 'own'
    if has_operator_standing(
        principal, target_project=area_project, operators=operators,
        web_operators=web_operators, owners=owners, authority_state=authority_state,
    ):
        return 'all'
    if has_pm_standing(
        principal, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, target_project=area_project,
        authority_state=authority_state, operators=operators,
        web_operators=web_operators, owners=owners,
    ):
        return 'all'
    if has_area_coordinator_standing(
        principal, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, authority_state=authority_state,
        operators=operators, web_operators=web_operators, owners=owners,
    ):
        return 'all'
    return 'own'


def decision_attester_counts(
    decision_project,
    role,
    author=None,
    *,
    area_project,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    web_operators=None,
):
    """R10 / Q5: whether a live decision_attest standing role+author counts as PM attester."""
    is_su_or_wop = False
    if isinstance(author, str) and author:
        u = _user_record(authority_state, author)
        if u is not None and (u.get('superuser') or author in normalize_web_operators(web_operators)):
            is_su_or_wop = True
    if role == 'operator' or is_su_or_wop:
        return True
    eff_r3 = r3_state
    if eff_r3 is None:
        eff_r3 = 'LIVE' if linked_program else 'STANDALONE'
    if eff_r3 in ('INDETERMINATE', 'RETIRED'):
        return False
    if eff_r3 == 'LIVE':
        return bool(linked_program and decision_project == linked_program
                    and role in ('operator', 'owner', 'coordinator', 'agent-coordinator'))
    if eff_r3 == 'STANDALONE':
        return bool(decision_project == area_project and role in ('operator', 'owner'))
    return False


# --- Party derivation & cross-kind comparison (E5, P2, P4) ---

def derive_party(principal, *, operators=None, web_operators=None, owners=None, authority_state=None):
    """Canonical party tuple for Principal (§1 Party column, E5)."""
    if principal is None or not principal.verified or principal.is_p4:
        return PARTY_UNKNOWN
    if principal.kind in ('host', 'admin'):
        return PARTY_OPERATOR
    if principal.kind == 'key':
        if has_operator_standing(
            principal, operators=operators, web_operators=web_operators,
            owners=owners, authority_state=authority_state,
        ):
            return PARTY_OPERATOR
        return ('principal', principal.key_principal)
    if principal.kind in ('session', 'credential'):
        if isinstance(principal.user_id, str) and principal.user_id:
            return ('person', principal.user_id)
        return PARTY_UNKNOWN
    return PARTY_UNKNOWN


def serialize_party(party):
    if isinstance(party, (list, tuple)) and party:
        return list(party)
    return list(PARTY_UNKNOWN)


def deserialize_party(raw):
    if isinstance(raw, (list, tuple)) and raw and all(isinstance(x, str) for x in raw):
        t = tuple(raw)
        if t == PARTY_OPERATOR:
            return PARTY_OPERATOR
        if t == PARTY_UNKNOWN:
            return PARTY_UNKNOWN
        if len(t) == 2 and t[0] in ('person', 'principal', 'name'):
            return t
    if isinstance(raw, str) and raw:
        if raw == 'operator':
            return PARTY_OPERATOR
        if raw == 'unknown':
            return PARTY_UNKNOWN
        if raw.startswith(('lane:', 'person:')):
            return ('principal', raw)
        if raw.startswith('usr_'):
            return ('person', raw)
    return PARTY_UNKNOWN


def _party_and_meta(
    item,
    *,
    area_project=None,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """Return (party_tuple, is_operator_or_pm, raw_actor_name) for a Principal, party tuple, or actor string."""
    if isinstance(item, Principal):
        party = derive_party(
            item, operators=operators, web_operators=web_operators,
            owners=owners, authority_state=authority_state,
        )
        is_op_pm = (
            party == PARTY_OPERATOR
            or has_operator_standing(
                item, target_project=area_project, operators=operators,
                web_operators=web_operators, owners=owners, authority_state=authority_state,
            )
            or has_pm_standing(
                item, area_project=area_project, linked_program=linked_program,
                r3_state=r3_state, target_project=linked_program or area_project,
                authority_state=authority_state, operators=operators,
                web_operators=web_operators, owners=owners,
            )
        )
        return party, is_op_pm, item.actor
    if isinstance(item, (list, tuple)) and item:
        t = deserialize_party(item)
        is_op_pm = (t == PARTY_OPERATOR)
        if not is_op_pm and len(t) == 2 and t[0] == 'person':
            p1 = Principal('web', 'session', t[1], t[1], user_id=t[1], verified=True)
            is_op_pm = (
                has_operator_standing(p1, operators=operators, web_operators=web_operators, authority_state=authority_state)
                or has_pm_standing(
                    p1, area_project=area_project, linked_program=linked_program,
                    r3_state=r3_state, authority_state=authority_state,
                    operators=operators, web_operators=web_operators, owners=owners,
                )
            )
        return t, is_op_pm, (t[1] if len(t) == 2 else None)
    if isinstance(item, dict) and 'kind' in item and 'verified' in item:
        p = deserialize_writer_authority(item)
        if p is None:
            return PARTY_UNKNOWN, False, item.get('actor')
        return _party_and_meta(
            p, area_project=area_project, linked_program=linked_program,
            r3_state=r3_state, authority_state=authority_state,
            operators=operators, web_operators=web_operators, owners=owners,
        )
    if isinstance(item, str) and item:
        if item == 'operator':
            return PARTY_OPERATOR, True, None
        if item == 'unknown':
            return PARTY_UNKNOWN, False, None
        if item.startswith(('lane:', 'person:')):
            ops = normalize_operators(operators)
            is_op = bool(isinstance(owners, dict) and any(owners.get(o) == item for o in ops))
            return (PARTY_OPERATOR if is_op else ('principal', item)), is_op, item
        # Check web authority_state (usr_ or agent_ -> person)
        if isinstance(authority_state, dict):
            users = authority_state.get('users') or {}
            if item in users and isinstance(users.get(item), dict):
                p1 = Principal('web', 'session', item, item, user_id=item, verified=True)
                return _party_and_meta(
                    p1, area_project=area_project, linked_program=linked_program,
                    r3_state=r3_state, authority_state=authority_state,
                    operators=operators, web_operators=web_operators, owners=owners,
                )
            agents = authority_state.get('agents') or {}
            if item in agents and isinstance(agents.get(item), dict):
                owner_uid = agents[item].get('owner')
                if isinstance(owner_uid, str) and owner_uid:
                    p2 = Principal('web', 'credential', item, item, user_id=owner_uid, agent_id=item, verified=True)
                    return _party_and_meta(
                        p2, area_project=area_project, linked_program=linked_program,
                        r3_state=r3_state, authority_state=authority_state,
                        operators=operators, web_operators=web_operators, owners=owners,
                    )
        # Check owners map -> principal
        if isinstance(owners, dict) and isinstance(owners.get(item), str):
            kp = owners[item]
            ops = normalize_operators(operators)
            is_op = bool(any(owners.get(o) == kp for o in ops) or item in ops)
            return (PARTY_OPERATOR if is_op else ('principal', kp)), is_op, item
        ops = normalize_operators(operators)
        if item in ops:
            return PARTY_OPERATOR, True, item
        return ('name', item.strip().lower()), False, item
    return PARTY_UNKNOWN, False, None


def resolve_verified_recommendation_party(
    rec,
    *,
    area_project=None,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """D10 / Q4 / R8: Resolve the historically proven verified party for a recommendation.

    Requires stored verified `rec['author_party']` (never `PARTY_UNKNOWN` and never `('name', ...)`).
    Zero fallback to current `authority_state['users']`, `owners`, or `operators` (PM ruling Q4).
    """
    if not isinstance(rec, dict):
        return PARTY_UNKNOWN
    raw_party = rec.get('author_party')
    if raw_party is not None:
        dp = deserialize_party(raw_party)
        if dp == PARTY_UNKNOWN or (isinstance(dp, tuple) and dp and dp[0] == 'name'):
            return PARTY_UNKNOWN
        return dp
    return PARTY_UNKNOWN


def is_same_party(
    left,
    right,
    *,
    area_project=None,
    linked_program=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    extra_same_party_fn=None,
):
    """Shared party comparison across ALL principal kinds (§1, E5, P2, P4).

    - P4 / PARTY_UNKNOWN is NEVER independent of anyone (returns True).
    - E5: PARTY_OPERATOR (P5, P7, P3 operator key) is the same party as EVERY Operator and EVERY PM on any route.
    - P2 credential shares its issuer's person party.
    - Also checks owners-map principal equality and folded-name equality for actor names.
    """
    lp, l_op_pm, l_actor = _party_and_meta(
        left, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, authority_state=authority_state,
        operators=operators, web_operators=web_operators, owners=owners,
    )
    rp, r_op_pm, r_actor = _party_and_meta(
        right, area_project=area_project, linked_program=linked_program,
        r3_state=r3_state, authority_state=authority_state,
        operators=operators, web_operators=web_operators, owners=owners,
    )
    if lp == PARTY_UNKNOWN or rp == PARTY_UNKNOWN:
        return True
    if lp == PARTY_OPERATOR and r_op_pm:
        return True
    if rp == PARTY_OPERATOR and l_op_pm:
        return True
    if lp == rp:
        return True
    if l_actor and r_actor:
        from review_workflow import same_party as _rw_same_party
        if _rw_same_party(l_actor, r_actor, owners):
            return True
        if callable(extra_same_party_fn) and extra_same_party_fn(l_actor, r_actor):
            return True
    return False


# --- R12 Stored authority & read-time re-check ([C]) ---

def serialize_writer_authority(
    principal,
    *,
    operators=None,
    web_operators=None,
    owners=None,
    authority_state=None,
):
    """Serialize a verified Principal for R12 stored authority (never a bare name)."""
    if not isinstance(principal, Principal) or not principal.verified or principal.is_p4:
        return None
    party = derive_party(
        principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
    )
    return {
        'schema_version': 1,
        'route': principal.route,
        'kind': principal.kind,
        'verified_id': principal.verified_id,
        'party': serialize_party(party),
        'verified': True,
        'actor': principal.actor,
        'user_id': principal.user_id,
        'agent_id': principal.agent_id,
        'credential_id': principal.credential_id,
        'key_principal': principal.key_principal,
        'key_projects': sorted(principal.key_projects) if principal.key_projects is not None else None,
    }


def deserialize_writer_authority(raw):
    """Reconstruct Principal from a stored R12 writer_authority dict, or None if invalid/P4/bare (C10)."""
    if not isinstance(raw, dict):
        return None
    if raw.get('verified') is not True:
        return None
    kind = raw.get('kind')
    route = raw.get('route')
    vid = raw.get('verified_id')
    if (route, kind) not in VALID_ROUTE_KINDS:
        return None
    if not isinstance(vid, str) or not vid.strip():
        return None
    kp = raw.get('key_principal')
    uid = raw.get('user_id') if isinstance(raw.get('user_id'), str) and raw.get('user_id').strip() else None
    aid = raw.get('agent_id') if isinstance(raw.get('agent_id'), str) and raw.get('agent_id').strip() else None
    cid = raw.get('credential_id') if isinstance(raw.get('credential_id'), str) and raw.get('credential_id').strip() else None
    if kind == 'key':
        if not isinstance(kp, str) or not kp.strip() or vid != kp:
            return None
    elif kp is not None:
        return None
    if kind == 'session':
        if not uid or vid != uid:
            return None
    if kind == 'credential':
        if not aid or not uid:
            return None
    kprojs_raw = raw.get('key_projects')
    if kprojs_raw is None:
        kprojs = None
    elif isinstance(kprojs_raw, list) and all(isinstance(x, str) and x.strip() == x and x for x in kprojs_raw):
        kprojs = frozenset(kprojs_raw)
    else:
        return None
    return Principal(
        route=route,
        kind=kind,
        verified_id=vid,
        actor=raw.get('actor') if isinstance(raw.get('actor'), str) else vid,
        user_id=uid,
        agent_id=aid,
        credential_id=cid,
        key_principal=kp if isinstance(kp, str) else None,
        key_projects=kprojs,
        verified=True,
    )


def recheck_stored_writer(
    record,
    required_standing,
    *,
    area_project,
    linked_program=None,
    r3_state=None,
    target_project=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """R12 & [C] (C10): Re-derive a stored record's writer standing NOW through the shared functions.

    Bare-name records (missing writer_authority), P4 records, writers who lost standing,
    missing owners/credentials, expired credentials, and read/state errors all return False.
    """
    if not isinstance(record, dict):
        return False
    wa = record.get('writer_authority')
    princ = deserialize_writer_authority(wa)
    if princ is None or not princ.verified or princ.is_p4:
        return False
    eff_target = target_project or area_project
    # Live binding checks by kind
    if princ.kind == 'session':
        if not isinstance(authority_state, dict) or _user_record(authority_state, princ.user_id) is None:
            return False
    elif princ.kind == 'credential':
        if not isinstance(authority_state, dict) or not princ.agent_id or not princ.credential_id:
            return False
        if not _credential_record_live(
            authority_state, princ.credential_id,
            expected_agent_id=princ.agent_id, expected_user_id=princ.user_id,
        ):
            return False
    elif princ.kind == 'key':
        # C10: NEVER skip live binding check when owners is None (fail closed!)
        if not isinstance(owners, dict) or owners.get(princ.actor) != princ.key_principal:
            return False
        if eff_target is not None and princ.key_projects is not None and eff_target not in princ.key_projects:
            return False
    elif princ.kind in ('host', 'admin'):
        # R12: P5/P7 must be verified on the live operators allowlist (not bare name on another route!)
        ops = normalize_operators(operators)
        if not ops or princ.verified_id not in ops:
            return False
        # Re-bind as P5 for standing derivation (admin CLI must still be allowlisted to count across routes)
        princ = Principal(
            route='host', kind='host', verified_id=princ.verified_id,
            actor=princ.verified_id, verified=True,
        )

    if required_standing == 'pm':
        return has_pm_standing(
            princ, area_project=area_project, linked_program=linked_program,
            r3_state=r3_state, target_project=target_project or area_project,
            authority_state=authority_state, operators=operators,
            web_operators=web_operators, owners=owners,
        )
    if required_standing == 'operator':
        return has_operator_standing(
            princ, target_project=target_project or area_project,
            operators=operators, web_operators=web_operators,
            owners=owners, authority_state=authority_state,
        )
    if required_standing == 'build_attribution_writer':
        return has_build_attribution_writer_standing(
            princ, area_project=area_project, linked_program=linked_program,
            r3_state=r3_state, authority_state=authority_state,
            operators=operators, web_operators=web_operators, owners=owners,
        )
    if required_standing == 'verified_contributor':
        return is_verified_contributor(princ)
    if required_standing == 'review_attribution_writer_local':
        return has_review_attribution_writer_standing(
            princ, is_shared_lane=False, area_project=area_project,
            linked_program=linked_program, r3_state=r3_state,
            authority_state=authority_state, operators=operators,
            web_operators=web_operators, owners=owners,
        )
    if required_standing == 'review_attribution_writer_shared':
        return has_review_attribution_writer_standing(
            princ, is_shared_lane=True, area_project=area_project,
            linked_program=linked_program, r3_state=r3_state,
            authority_state=authority_state, operators=operators,
            web_operators=web_operators, owners=owners,
        )
    return False


# --- R3 Link State Derivation (E1, E4, C3, R12) ---

def _unlink_c3_not_voided(area_project, unlinked, program_board, link_state, link_accepted_at):
    """Whether dispatch-unlink-v1 has NOT been voided by C3 (live re-link or shared lane-set listing area)."""
    if not isinstance(unlinked, dict) or unlinked.get('kind') != 'dispatch-unlink-v1':
        return False
    if unlinked.get('project') != area_project:
        return False
    if link_state == 'linked':
        return False
    unlinked_at = str(unlinked.get('unlinked_at') or '')
    if unlinked_at and isinstance(link_accepted_at, str) and link_accepted_at and link_accepted_at > unlinked_at:
        return False
    prog_rev_at_unlink = unlinked.get('program_revision_at_unlink')
    unlinked_prog = unlinked.get('program')
    if isinstance(unlinked_prog, str) and unlinked_prog.strip():
        # D07 / C3: a missing or mismatched program snapshot cannot prove C3 was NOT voided!
        if not isinstance(program_board, dict):
            return False
        if program_board.get('project') not in (None, unlinked_prog):
            return False
    if isinstance(program_board, dict):
        # C08 / C3: check durable c3_area_invalidations ledger FIRST (survives later area removal from lane!)
        c3_inv = (program_board.get('c3_area_invalidations') or {}).get(area_project)
        if isinstance(c3_inv, dict):
            inv_rev = c3_inv.get('last_listed_revision')
            inv_at = str(c3_inv.get('last_listed_at') or '')
            if isinstance(prog_rev_at_unlink, int) and isinstance(inv_rev, int) and inv_rev > prog_rev_at_unlink:
                return False
            if unlinked_at and inv_at and inv_at > unlinked_at:
                return False
        for lane in (program_board.get('lanes') or {}).values():
            if not isinstance(lane, dict):
                continue
            if area_project not in (lane.get('areas') or ()):
                continue
            lane_rev = lane.get('lane_revision')
            updated_at = str(lane.get('updated_at') or '')
            if isinstance(prog_rev_at_unlink, int) and isinstance(lane_rev, int) and lane_rev > prog_rev_at_unlink:
                return False
            if unlinked_at and updated_at and updated_at > unlinked_at:
                return False
    return True


def derive_r3_link_state(
    *,
    area_project,
    area_board=None,
    program_board=None,
    linked_program=None,
    link_state=None,
    link_accepted_at=None,
    program_ref_count=None,
    program_ever=False,
    corrupt_reason=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
):
    """R3 Link state derivation: returns EXACTLY ONE of 'LIVE', 'STANDALONE', 'RETIRED', 'INDETERMINATE'.

    Implements E1 (RETIRED even with active local lane), E4 (write-once program_ever),
    C3 (live re-link or shared lane-set voids unlink), Q5 + R12/[C] (unlink writer re-checked NOW),
    and C02 (LIVE requires exact program_ref_count == 1).
    """
    if corrupt_reason:
        return 'INDETERMINATE'
    if isinstance(area_board, dict) and area_board.get('project') not in (None, area_project):
        return 'INDETERMINATE'
    if isinstance(program_board, dict) and linked_program and program_board.get('project') not in (None, linked_program):
        return 'INDETERMINATE'
    if type(program_ref_count) is bool or (program_ref_count is not None and type(program_ref_count) is not int):
        return 'INDETERMINATE'
    if isinstance(program_ref_count, int) and (program_ref_count < 0 or program_ref_count >= 2):
        return 'INDETERMINATE'

    if (link_state == 'linked' and isinstance(linked_program, str) and linked_program
            and type(program_ref_count) is int and program_ref_count == 1):
        return 'LIVE'

    # Check RETIRED: link is not 'linked', valid PM unlink exists that C3 has not voided,
    # AND its R12 stored writer still holds PM standing NOW (in RETIRED -> superuser or Operator, Q5).
    unlinked = area_board.get('unlinked') if isinstance(area_board, dict) else None
    if _unlink_c3_not_voided(area_project, unlinked, program_board, link_state, link_accepted_at):
        writer_ok = recheck_stored_writer(
            unlinked, 'pm',
            area_project=area_project,
            linked_program=linked_program or unlinked.get('program'),
            r3_state='RETIRED',
            target_project=area_project,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
        if writer_ok:
            return 'RETIRED'
        return 'INDETERMINATE'

    # Check STANDALONE: no program ref exists AND write-once program_ever is unset
    eff_program_ever = bool(program_ever) or bool(isinstance(area_board, dict) and area_board.get('program_ever'))
    has_retired_unlinks = bool(isinstance(area_board, dict) and (area_board.get('retired_unlinks') or ()))
    ref_zero = (program_ref_count is None or (type(program_ref_count) is int and program_ref_count == 0))
    if (ref_zero and linked_program is None and link_state is None
            and not eff_program_ever and not has_retired_unlinks and unlinked is None):
        return 'STANDALONE'

    return 'INDETERMINATE'


# --- Single S1 Authority Decision (r9 v3 §1, §3, §5, B3, Q5) ---

VALID_BACKENDS = ('canonical', 'inprocess', 'admin')
VALID_DISCOVERY = ('proven_unpaired', 'active_candidate', 'inprocess_unverified', 'unreadable')


@dataclass(frozen=True)
class LinkEvidence:
    """Frozen server-side link & board discovery evidence fed into decide_authority()."""

    discovery: str = 'active_candidate'
    area_board: Optional[dict] = None
    program_board: Optional[dict] = None
    unlink_program_board: Optional[dict] = None
    linked_program: Optional[str] = None
    link_state: Optional[str] = None
    link_accepted_at: Optional[str] = None
    program_ref_count: Optional[int] = None
    program_ever_history: bool = False
    corrupt_reason: Optional[str] = None
    area_ref_version: Optional[str] = None
    program_ref_version: Optional[str] = None


@dataclass(frozen=True)
class BoardActivation:
    """Frozen activation verdict derived inside decide_authority().

    Supports both attribute access (`act.active`) and mapping access (`act['active']`, `act.get(...)`).
    """

    active: bool
    retired: bool = False
    r3_state: str = 'STANDALONE'
    local_only: bool = False
    reason: Optional[str] = None
    refusal_code: Optional[str] = None
    refusal_status: int = 409
    refusal_template: Optional[str] = None

    def __getitem__(self, key):
        return getattr(self, key)

    def get(self, key, default=None):
        return getattr(self, key, default)

    def raise_if_refused(self, item_label='<item>'):
        if self.refusal_code is not None:
            msg = (self.refusal_template or 'Pairing refused for %s') % (item_label,)
            raise PairingRefusal(msg, status=self.refusal_status, code=self.refusal_code)


def _has_active_local_lane(area_board):
    if not isinstance(area_board, dict):
        return False
    for lane in (area_board.get('lanes') or {}).values():
        if isinstance(lane, dict) and lane.get('active', True):
            return True
    return False


def _derive_activation(area_project, r3_state, evidence):
    if evidence.corrupt_reason:
        return BoardActivation(
            active=True, retired=False, r3_state='INDETERMINATE', local_only=False,
            reason='corrupt_registry',
            refusal_code='corrupt_registry', refusal_status=409,
            refusal_template=(
                'Pairing refused for %%s: configured dispatch board registry cannot be verified (%s); '
                'repair or re-target the registry before proceeding.' % (evidence.corrupt_reason,)
            ),
        )
    if evidence.discovery == 'unreadable':
        return BoardActivation(
            active=True, retired=False, r3_state='INDETERMINATE', local_only=False,
            reason='link_unreadable',
            refusal_code='link_unreadable', refusal_status=503,
            refusal_template=(
                'Pairing refused for %%s: program link references for area %s cannot be verified.'
                % (area_project,)
            ),
        )
    area_board = evidence.area_board
    program_board = evidence.program_board if evidence.linked_program else evidence.unlink_program_board
    if isinstance(area_board, dict) and area_board.get('project') not in (None, area_project):
        return BoardActivation(
            active=True, retired=False, r3_state='INDETERMINATE', local_only=False,
            reason='corrupt_registry',
            refusal_code='corrupt_registry', refusal_status=409,
            refusal_template=(
                'Pairing refused for %%s: configured dispatch board registry cannot be verified '
                '(project mismatch: board is for %r, current project is %r); '
                'repair or re-target the registry before proceeding.'
                % (area_board.get('project'), area_project)
            ),
        )
    if (isinstance(program_board, dict) and evidence.linked_program
            and program_board.get('project') not in (None, evidence.linked_program)):
        return BoardActivation(
            active=True, retired=False, r3_state='INDETERMINATE', local_only=False,
            reason='corrupt_registry',
            refusal_code='corrupt_registry', refusal_status=409,
            refusal_template=(
                'Pairing refused for %%s: configured program dispatch board registry cannot be verified '
                '(project mismatch: board is for %r, linked program is %r); '
                'repair or re-target the registry before proceeding.'
                % (program_board.get('project'), evidence.linked_program)
            ),
        )
    if r3_state == 'RETIRED':
        if _has_active_local_lane(area_board):
            return BoardActivation(
                active=True, retired=True, r3_state='RETIRED',
                local_only=True, reason='dispatch-unlink-v1-local-active',
            )
        return BoardActivation(
            active=False, retired=True, r3_state='RETIRED',
            local_only=False, reason='dispatch-unlink-v1',
        )
    if r3_state == 'INDETERMINATE':
        detail = evidence.link_state or (
            'inprocess_unverified' if evidence.discovery == 'inprocess_unverified' else 'missing'
        )
        return BoardActivation(
            active=True, retired=False, r3_state='INDETERMINATE', local_only=False,
            reason=detail,
            refusal_code='non_live_link', refusal_status=409,
            refusal_template=(
                'Pairing refused for %%s: program link for area %s is indeterminate (%s); '
                'pairing cannot be bypassed by dropping or breaking the link '
                '(retire only via PM-attested dispatch-unlink-v1).' % (area_project, detail)
            ),
        )
    if r3_state == 'LIVE':
        if area_board is not None or evidence.program_board is not None:
            return BoardActivation(active=True, retired=False, r3_state='LIVE', local_only=False)
        return BoardActivation(active=False, retired=False, r3_state='LIVE', local_only=False)
    # STANDALONE
    if area_board is not None:
        return BoardActivation(active=True, retired=False, r3_state='STANDALONE', local_only=True)
    return BoardActivation(
        active=False, retired=False, r3_state='STANDALONE', local_only=False,
        reason=('proven_unpaired' if evidence.discovery == 'proven_unpaired' else None),
    )


@dataclass(frozen=True)
class AuthorityDecision:
    """Single frozen S1 authority decision derived by decide_authority() (r9 v3 §1)."""

    backend: str
    pm_ceiling: bool
    principal: Optional[Principal]
    party: tuple
    area_project: str
    target_project: Optional[str]
    target_scope: str
    evidence: LinkEvidence
    r3_state: str
    activation: BoardActivation
    is_operator: bool
    is_pm: bool
    is_area_coord: bool
    is_own_area_coord: bool
    can_write_build_attribution: bool
    can_write_review_attribution_local: bool
    can_write_review_attribution_shared: bool
    is_verified_contributor: bool
    board_read_scope: Optional[str]
    board_read_refusal_message: Optional[str] = None
    authority_state: Optional[dict] = None
    operators: object = None
    web_operators: object = None
    owners: Optional[dict] = None

    def require_board_read_scope(self):
        if self.board_read_refusal_message is not None:
            raise PairingRefusal(self.board_read_refusal_message, status=403, code='forbidden')
        return self.board_read_scope or 'own'

    def recheck_stored_writer(self, record, required_standing, *, target_project=None):
        if not self.pm_ceiling and required_standing in ('pm', 'review_attribution_writer_shared'):
            return False
        linked_prog = self.evidence.linked_program if self.pm_ceiling else None
        return recheck_stored_writer(
            record,
            required_standing,
            area_project=self.area_project,
            linked_program=linked_prog,
            r3_state=self.r3_state,
            target_project=target_project or self.area_project,
            authority_state=self.authority_state,
            operators=self.operators,
            web_operators=self.web_operators,
            owners=self.owners,
        )

    def is_same_party(self, left, right, *, extra_same_party_fn=None):
        linked_prog = self.evidence.linked_program if self.pm_ceiling else None
        return is_same_party(
            left,
            right,
            area_project=self.area_project,
            linked_program=linked_prog,
            r3_state=self.r3_state,
            authority_state=self.authority_state,
            operators=self.operators,
            web_operators=self.web_operators,
            owners=self.owners,
            extra_same_party_fn=extra_same_party_fn,
        )

    def derive_author_verified(self, reviewer_lane):
        return derive_author_verified(self.principal, reviewer_lane)

    def decision_attester_counts(self, decision_project, role, author=None):
        if not self.pm_ceiling:
            return False
        return decision_attester_counts(
            decision_project,
            role,
            author=author,
            area_project=self.area_project,
            linked_program=self.evidence.linked_program,
            r3_state=self.r3_state,
            authority_state=self.authority_state,
            web_operators=self.web_operators,
        )

    def approve_operator_allowed(self, actor, *, owners=None, allow_unscoped_host=False):
        princ = self.principal
        if princ is None:
            if not allow_unscoped_host or os.environ.get(VIA_SSH_ENV):
                return False
            princ = Principal(route='host', kind='host', verified_id=actor, actor=actor, verified=bool(actor))
        # Listed operators / web operators / superusers do not need `.sessions.json` to be readable.
        if has_operator_standing(
            princ,
            target_project=self.area_project,
            operators=self.operators,
            web_operators=self.web_operators,
            owners=None,
            authority_state=self.authority_state,
        ):
            return True
        eff_owners = owners if owners is not None else self.owners
        if callable(eff_owners):
            from review_workflow import owner_map
            eff_owners = owner_map(eff_owners)
        return has_operator_standing(
            princ,
            target_project=self.area_project,
            operators=self.operators,
            web_operators=self.web_operators,
            owners=eff_owners,
            authority_state=self.authority_state,
        )

    def resolve_verified_recommendation_party(self, rec):
        return resolve_verified_recommendation_party(
            rec,
            area_project=self.area_project,
            linked_program=(self.evidence.linked_program if self.pm_ceiling else None),
            r3_state=self.r3_state,
            authority_state=self.authority_state,
            operators=self.operators,
            web_operators=self.web_operators,
            owners=self.owners,
        )

    def serialize_writer_authority(self):
        return serialize_writer_authority(
            self.principal,
            operators=self.operators,
            web_operators=self.web_operators,
            owners=self.owners,
            authority_state=self.authority_state,
        )

    def serialize_party(self, party=None):
        return serialize_party(self.party if party is None else party)


def decision_from_dispatch_context(
    dispatch_context,
    *,
    actor=None,
    area_project=None,
    area_store=None,
    operators=None,
    owners=None,
):
    """Return the pre-derived AuthorityDecision from dispatch_context, or derive one via decide_authority
    for direct unit-test callers that invoke review/work helpers without endpoint._resolve_dispatch_context."""
    dctx = dispatch_context if isinstance(dispatch_context, dict) else {}
    existing = dctx.get('decision')
    if isinstance(existing, AuthorityDecision):
        return existing
    eff_owners = dctx.get('owners') if isinstance(dctx.get('owners'), dict) else owners
    if callable(eff_owners):
        try:
            from review_workflow import owner_map
            eff_owners = owner_map(eff_owners)
        except Exception:
            eff_owners = None
    eff_area_store = dctx.get('area_store') or area_store
    eff_project = area_project or (eff_area_store.project_id if eff_area_store is not None else None) or ''
    area_snap = eff_area_store.read_raw() if (eff_area_store is not None and eff_area_store.exists()) else None
    prog_store = dctx.get('program_store')
    prog_snap = prog_store.read_raw() if (prog_store is not None and prog_store.exists()) else None
    unlink_prog_snap = dctx.get('unlink_program_board')
    linked_prog = dctx.get('program') or (prog_store.project_id if prog_store is not None else None)
    prog_ever = bool(dctx.get('program_ever'))
    link_state = dctx.get('link_state')
    ref_cnt = dctx.get('program_ref_count')
    if area_snap is None and prog_snap is None and unlink_prog_snap is None and not prog_ever and link_state is None and not ref_cnt:
        disc = 'proven_unpaired'
        if ref_cnt is None:
            ref_cnt = 0
    else:
        disc = dctx.get('discovery') or 'active_candidate'
    ev = LinkEvidence(
        discovery=disc,
        area_board=area_snap,
        program_board=prog_snap,
        unlink_program_board=unlink_prog_snap,
        linked_program=linked_prog,
        link_state=link_state,
        link_accepted_at=dctx.get('link_accepted_at'),
        program_ref_count=ref_cnt,
        program_ever_history=prog_ever,
        corrupt_reason=dctx.get('corrupt_reason'),
    )
    princ = dctx.get('principal')
    if not isinstance(princ, Principal):
        princ = principal_from_dispatch_context(dctx, actor=actor)
    dec = decide_authority(
        backend='canonical',
        principal_evidence=princ,
        area_project=eff_project,
        target_project=eff_project,
        target_scope='area',
        evidence=ev,
        authority_state=dctx.get('authority_state'),
        operators=operators,
        web_operators=dctx.get('web_operators'),
        owners=eff_owners,
        requested_scope=dctx.get('board_scope'),
    )
    if dctx.get('is_pm') is True and not dec.is_pm and dec.r3_state != 'INDETERMINATE':
        import dataclasses
        dec = dataclasses.replace(dec, is_pm=True, is_area_coord=True)
    return dec


def decide_authority(
    *,
    backend,
    principal_evidence,
    area_project,
    target_project=None,
    target_scope='area',
    evidence=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    requested_scope=None,
):
    """ONE single S1 authority derivation function across canonical, inprocess, and admin backends."""
    if backend not in VALID_BACKENDS:
        raise ValueError('Invalid authority backend %r' % (backend,))
    if target_scope not in ('area', 'shared'):
        raise ValueError('Invalid target_scope %r' % (target_scope,))
    pm_ceiling = (backend != 'inprocess')
    ev = evidence if isinstance(evidence, LinkEvidence) else LinkEvidence()
    if ev.discovery not in VALID_DISCOVERY:
        raise ValueError('Invalid discovery state %r' % (ev.discovery,))

    # Normalize principal_evidence into a verified Principal (server-side only, R1)
    if isinstance(principal_evidence, Principal):
        princ = principal_evidence
    elif isinstance(principal_evidence, dict):
        if backend == 'inprocess':
            princ = resolve_inprocess_principal(
                principal_evidence.get('principal'), authority_state=authority_state,
            )
        else:
            princ = resolve_endpoint_principal(
                actor=principal_evidence.get('actor'),
                project=area_project,
                authority_config=principal_evidence.get('authority_config'),
                request=principal_evidence.get('request'),
                authority_state=authority_state,
                via_ssh=principal_evidence.get('via_ssh'),
                key_projects=principal_evidence.get('key_projects'),
                key_principal=principal_evidence.get('key_principal'),
                owners=owners,
                owners_loader=principal_evidence.get('owners_loader'),
                capability=principal_evidence.get('capability'),
                fallback_uid=principal_evidence.get('fallback_uid'),
                verify_project_capability=principal_evidence.get('verify_project_capability', True),
            )
    elif principal_evidence is None:
        princ = None
    else:
        princ = resolve_inprocess_principal(principal_evidence, authority_state=authority_state)

    eff_prog_board = ev.program_board if ev.linked_program else ev.unlink_program_board
    if ev.corrupt_reason or ev.discovery == 'unreadable':
        r3_state = 'INDETERMINATE'
    elif (ev.discovery == 'proven_unpaired' and not ev.program_ever_history
            and ev.area_board is None and ev.corrupt_reason is None):
        r3_state = 'STANDALONE'
    elif ev.discovery == 'inprocess_unverified':
        r3_state = 'INDETERMINATE'
    else:
        r3_state = derive_r3_link_state(
            area_project=area_project,
            area_board=ev.area_board,
            program_board=eff_prog_board,
            linked_program=(ev.linked_program if pm_ceiling else None),
            link_state=ev.link_state,
            link_accepted_at=ev.link_accepted_at,
            program_ref_count=ev.program_ref_count,
            program_ever=ev.program_ever_history,
            corrupt_reason=ev.corrupt_reason,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )

    # On inprocess, shared scope ALWAYS fails closed as INDETERMINATE (D11 / decision-711)
    if not pm_ceiling and target_scope == 'shared':
        r3_state = 'INDETERMINATE'

    activation = _derive_activation(area_project, r3_state, ev)
    eff_linked = ev.linked_program if pm_ceiling else None
    eff_target = target_project if target_project is not None else (
        eff_linked if (target_scope == 'shared' and eff_linked) else area_project
    )

    is_op = has_operator_standing(
        princ,
        target_project=eff_target,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
        authority_state=authority_state,
    )
    if pm_ceiling:
        is_pm_val = has_pm_standing(
            princ,
            area_project=area_project,
            linked_program=eff_linked,
            r3_state=r3_state,
            target_project=eff_target,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
    else:
        # Q5 / decision-711: pm_ceiling=False clamps is_pm to False for EVERY principal on inprocess!
        is_pm_val = False

    is_own_ac = has_area_coordinator_standing(
        princ,
        area_project=area_project,
        linked_program=None,
        r3_state=r3_state,
        authority_state=authority_state,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
        include_live_pm=False,
    )
    if pm_ceiling:
        is_ac = has_area_coordinator_standing(
            princ,
            area_project=area_project,
            linked_program=eff_linked,
            r3_state=r3_state,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
            include_live_pm=True,
        )
    else:
        is_ac = is_own_ac

    verified_contrib = is_verified_contributor(princ)
    can_build_attr = bool(verified_contrib and (is_ac or is_pm_val))
    can_rev_attr_local = bool(verified_contrib and is_own_ac)
    can_rev_attr_shared = bool(pm_ceiling and verified_contrib and is_pm_val)

    party = derive_party(
        princ, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
    )

    board_scope = None
    board_refusal_msg = None
    if princ is None or princ.is_p4:
        if activation.active:
            board_refusal_msg = (
                'Board read refused: unverified SSH key (P4) may not read an active dispatch board; '
                'enable bound_keys_only and use a principal-bound key.'
            )
        else:
            board_scope = 'own'
    elif requested_scope == 'own':
        board_scope = 'own'
    elif is_op or is_pm_val or is_ac:
        board_scope = 'all'
    else:
        board_scope = 'own'

    return AuthorityDecision(
        backend=backend,
        pm_ceiling=pm_ceiling,
        principal=princ,
        party=party,
        area_project=area_project,
        target_project=eff_target,
        target_scope=target_scope,
        evidence=ev,
        r3_state=r3_state,
        activation=activation,
        is_operator=bool(is_op),
        is_pm=bool(is_pm_val),
        is_area_coord=bool(is_ac),
        is_own_area_coord=bool(is_own_ac),
        can_write_build_attribution=can_build_attr,
        can_write_review_attribution_local=can_rev_attr_local,
        can_write_review_attribution_shared=can_rev_attr_shared,
        is_verified_contributor=bool(verified_contrib),
        board_read_scope=board_scope,
        board_read_refusal_message=board_refusal_msg,
        authority_state=authority_state,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
    )
