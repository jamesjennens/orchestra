#!/usr/bin/env python3
"""Interview links (kittrial-5bb.672, slice 1): a project member sends a person outside the project
ONE link to ONE interview.

The model is the password-reset value of ``http_auth.Service`` and the invite link (``invites.py``):
the token is ``secrets.token_urlsafe(32)``, the service keeps only its SHA-256 (``http_auth.token_hash``)
as the key of ``state['interview_links']``, it lives a fixed time on both clocks (``Service._expired``)
and it binds once. Interview links are kept under their OWN key, never under ``state['invites']``: an
older kit treats an invite that is not ``existing`` as a new-person invite and would redeem a link into
an account (docs/INTERVIEW_LINKS_DESIGN.md, section 0). The state store keeps a key it does not know
while ``schema_version`` stays 1, so nothing here bumps it.

The first part is the record: the ids, the fields, what each state requires of them, the label a
guest is named by, and ``status``. The second part (slice 1, step 2) is what a member does with a
link through the service: create, list, read, revoke, "Not them", re-issue, "Start again" and
confirm the binding, each under ``store.lock``; the guest's view and bind follow in step 3.

* **The clocks.** A life is checked on both clocks, as every auth life is. ``expires_at`` is a
  deadline on the service's monotone clock (``Service._expiry_now``); ``issued_raw`` with ``ttl`` is
  the same life on the raw host clock. A guest session has the same pair at its bind (``bound_issued_*``
  and ``bound_ttl``). A timestamp people read (``created_at``, ``bound_at``, ...) is ISO text and is
  never compared.
* **The state.** ``state`` is what was last done to a link: ``pending`` until it binds, ``bound`` then,
  ``revoked`` by a person, by the fifth wrong check code, by a re-check or by a restore of the web state,
  ``finished`` when the guest confirms the summary, and ``expired`` once the sweep has found a pending
  link past its life. :func:`status` answers the same five, and answers ``expired`` for a pending link
  whose life has passed on either clock before the sweep has written it.
* **A guest is never an account** (design M4). The record holds a guest token only as
  ``bound_session_hash``; nothing here makes a session, a credential or a user for a guest.
"""
import math
import re
import secrets
import shutil

import interview_store
from http_auth import (HttpError, conflict, forbidden, hash_password, invalid, needs_rehash, new_token,
                       not_found, now_iso, token_hash, verify_password)
from http_authority import CAP_INTERVIEWS_INVITE, CAP_READ
from rooms import _timestamp

SCHEMA_VERSION = 1
LINK_ID = interview_store.LINK_ID
INTERVIEW_ID = interview_store.INTERVIEW_ID
#: The kit's id forms (``Service.create_user``, ``create_agent`` and ``_issue_agent_credential_locked``).
USER_ID = re.compile(r'usr_[0-9a-f]{16}\Z')
AGENT_ID = re.compile(r'agent_[0-9a-f]{16}\Z')
CREDENTIAL_ID = re.compile(r'cred_[0-9a-f]{16}\Z')
#: The rule of a project id, as ``invites.PROJECT_ID`` has it.
PROJECT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
SHA256_HEX = re.compile(r'[0-9a-f]{64}\Z')
#: A guest session's CSRF value, as a member session keeps its own (``new_token()``).
CSRF_VALUE = re.compile(r'[A-Za-z0-9_-]{20,200}\Z')
#: The six digits of a check code in the kit's slow password-hash form (``http_auth.hash_password``).
#: A bare hash of six digits is reversed from a copied state file in under a second.
CHECK_CODE_HASH = re.compile(r'scrypt\$[1-9][0-9]*\$[1-9][0-9]*\$[1-9][0-9]*\$[0-9a-f]{32}\$[0-9a-f]{64}\Z')
ID_MAX = 200
ADDRESS_GROUP_MAX = 100
BROWSER_FAMILY_MAX = 40
#: How long a link lives before it binds: 72 hours unless the inviter asks for less or more, at
#: most 7 days, as an invite does.
DEFAULT_TTL = 72 * 3600
MIN_TTL = 3600
MAX_TTL = 7 * 24 * 3600

STATES = ('pending', 'bound', 'finished', 'revoked', 'expired')
UNBOUND = ('pending', 'expired')
BINDING_HOW = interview_store.BINDING_HOW
#: Who ended a link when no account did. The notice reads the string; there is no extra field.
RESTORE = '(restore)'
CHECK_CODE = '(check code)'
RECHECK = 're-check: '
RECHECK_ARCHIVED = RECHECK + 'project archived'
RECHECK_INVITER = RECHECK + 'inviter right'

RECORD_FIELDS = frozenset((
    'schema_version', 'id', 'project', 'inviter', 'label', 'interview_id',
    # the link's life, on both clocks
    'created_at', 'created_raw', 'issued_at', 'issued_raw', 'ttl', 'expires_at',
    'check_code_hash', 'check_code_misses', 'state',
    # the bind: when, from where, and the guest session on both clocks
    'bound_at', 'bound_session_hash', 'bound_csrf', 'bound_from',
    'bound_issued_at', 'bound_issued_raw', 'bound_ttl',
    'bind_nonce_hash', 'bind_nonce_until',
    'binding_confirmed_by', 'binding_confirmed_at', 'binding_confirmed_how',
    # the interviewer (a later slice; always empty here)
    'interviewer_agent_id', 'interviewer_credential_id', 'consenting_owner', 'consented_at',
    # the end: the confirmed summary, the items it made, and how the link ended
    'confirmed_summary_sequence', 'confirmed_drafts_digest', 'items_complete_at', 'recovery_fault_at',
    'reissued_from', 'finished_at', 'revoked_by', 'revoked_at'))

#: What a link holds from the moment it bound, whether or not its session has ended since.
BIND_STAMPS = ('bound_at', 'bound_issued_at', 'bound_issued_raw', 'bound_ttl')
#: Everything a bind writes; an unbound link (pending, or expired unused) holds none of it.
BIND_FIELDS = BIND_STAMPS + ('bound_session_hash', 'bound_csrf', 'bound_from', 'bind_nonce_hash',
                             'bind_nonce_until')

LABEL_TAKEN = 'That label is the name of an account here; choose another.'

_CONTROL = re.compile(r'[\x00-\x1f\x7f]')


# -- shapes ---------------------------------------------------------------------------------------
def _moment(value):
    """A reading of a clock as the service writes it: a finite number above zero, never a bool."""
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _count(value, least=0):
    """A whole number from ``least`` up, never a bool."""
    return type(value) is int and value >= least


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _iso(value):
    """Whether ``value`` is a timestamp with a zone, as ``http_auth.now_iso`` writes one."""
    if not isinstance(value, str):
        return False
    try:
        _timestamp(value, 'timestamp')
    except ValueError:
        return False
    return True


def _plain_line(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and not _CONTROL.search(value)


def _bound_from(value):
    if not isinstance(value, dict) or set(value) != {'address_group', 'browser_family'}:
        return False
    return _plain_line(value['address_group'], ADDRESS_GROUP_MAX) and \
        _plain_line(value['browser_family'], BROWSER_FAMILY_MAX)


def _actor(value):
    """An account's id, or one of the service's own names for what ended a link."""
    if not isinstance(value, str):
        return False
    if USER_ID.fullmatch(value):
        return True
    return value in (RESTORE, CHECK_CODE) or (value.startswith(RECHECK) and _plain_line(value, ID_MAX))


def check_record(record):
    """The one shape of a stored link record, and what its state requires of it.

    Raises ``ValueError``, naming the field, for a record the service could not have written. Such a
    record is no link: it binds nothing, names nobody and is listed by nobody.
    """
    if not isinstance(record, dict):
        raise ValueError('Invalid interview link record')
    if set(record) != RECORD_FIELDS:
        raise ValueError('Invalid interview link record: its fields are not the record\'s own')

    def require(ok, field):
        if not ok:
            raise ValueError('Invalid interview link record: %s' % field)

    require(type(record['schema_version']) is int and record['schema_version'] == SCHEMA_VERSION,
            'schema_version')
    for field, pattern in (('id', LINK_ID), ('interview_id', INTERVIEW_ID), ('project', PROJECT_ID),
                           ('inviter', USER_ID)):
        require(_matches(record[field], pattern), field)
    require(_plain_line(record['label'], interview_store.LABEL_MAX), 'label')
    require(_iso(record['created_at']), 'created_at')
    for field in ('bound_at', 'binding_confirmed_at', 'consented_at', 'items_complete_at',
                  'recovery_fault_at', 'finished_at', 'revoked_at'):
        require(record[field] is None or _iso(record[field]), field)
    for field in ('created_raw', 'issued_at', 'issued_raw', 'expires_at'):
        require(_moment(record[field]), field)
    for field in ('bound_issued_at', 'bound_issued_raw', 'bind_nonce_until'):
        require(record[field] is None or _moment(record[field]), field)
    require(_count(record['ttl'], 1), 'ttl')
    require(record['bound_ttl'] is None or _count(record['bound_ttl'], 1), 'bound_ttl')
    require(_count(record['check_code_misses']), 'check_code_misses')
    for field, pattern in (('bound_session_hash', SHA256_HEX), ('bind_nonce_hash', SHA256_HEX),
                           ('confirmed_drafts_digest', SHA256_HEX), ('bound_csrf', CSRF_VALUE),
                           ('reissued_from', LINK_ID)):
        require(record[field] is None or _matches(record[field], pattern), field)
    # The kit's floor for a password verifier holds for a check code: six digits need the slow form.
    require(record['check_code_hash'] is None or
            (_matches(record['check_code_hash'], CHECK_CODE_HASH) and not needs_rehash(record['check_code_hash'])),
            'check_code_hash')
    require(record['bound_from'] is None or _bound_from(record['bound_from']), 'bound_from')
    require(record['binding_confirmed_by'] is None or _matches(record['binding_confirmed_by'], USER_ID),
            'binding_confirmed_by')
    require(record['binding_confirmed_how'] is None or record['binding_confirmed_how'] in BINDING_HOW,
            'binding_confirmed_how')
    for field, pattern in (('interviewer_agent_id', AGENT_ID), ('interviewer_credential_id', CREDENTIAL_ID),
                           ('consenting_owner', USER_ID)):
        require(record[field] is None or _matches(record[field], pattern), field)
    require(record['confirmed_summary_sequence'] is None or _count(record['confirmed_summary_sequence'], 1),
            'confirmed_summary_sequence')
    require(record['revoked_by'] is None or _actor(record['revoked_by']), 'revoked_by')
    state = record['state']
    require(isinstance(state, str) and state in STATES, 'state')

    if state in UNBOUND:
        for field in BIND_FIELDS:
            require(record[field] is None, '%s on an unbound link' % field)
    elif state in ('bound', 'finished'):
        for field in BIND_STAMPS:
            require(record[field] is not None, '%s on a link that bound' % field)
    # A session may end while the link stays bound ("Forget this browser"): its hash goes, and the
    # CSRF value, which is worth nothing without the hash, goes with it.
    require(record['bound_csrf'] is None or record['bound_session_hash'] is not None, 'bound_csrf')
    require((record['bind_nonce_hash'] is None) == (record['bind_nonce_until'] is None), 'the bind nonce')
    confirmed = (record['binding_confirmed_by'], record['binding_confirmed_at'], record['binding_confirmed_how'])
    require(all(value is None for value in confirmed) or all(value is not None for value in confirmed),
            'the binding confirmation')
    require((state == 'revoked') == (record['revoked_at'] is not None) == (record['revoked_by'] is not None),
            'revoked')
    require((state == 'finished') == (record['finished_at'] is not None), 'finished')
    return record


def fold_name(value):
    """A name folded for comparison: lower case, without spaces or punctuation."""
    return interview_store.fold(value)


def check_label(value, state):
    """The label a guest is named by: the store's form rule, and no account's username or display name.

    Names are compared folded (:func:`fold_name`), so "Cora Lee", "coralee" and "Cora-Lee" are one
    name, and a disabled account keeps its name. Returns the label as it is stored: stripped, one line.
    """
    try:
        text = interview_store.check_label_form(value)
    except interview_store.Refusal as error:
        raise HttpError(error.status, error.code, str(error)) from None
    folded = fold_name(text)
    for user in (state.get('users') or {}).values():
        for name in ((user.get('username'), user.get('display_name')) if isinstance(user, dict) else ()):
            if isinstance(name, str) and name.strip() and fold_name(name) == folded:
                raise invalid(LABEL_TAKEN)
    return text


def new_link_id():
    """A link id: 48 random bits, as an interview's. Neither id is derived from the token."""
    return 'il-' + secrets.token_hex(6)


def new_record(service, *, project, inviter, inviter_name, label, interview_id,
               ttl=DEFAULT_TTL, check_code_hash=None, reissued_from=None):
    """A pending record and the token it is keyed by; the caller files it under ``token_hash(token)``.

    Nothing is written here: the caller adds the record under the store lock, in one
    ``Service._widening`` with the interview it names. What is refused is the inviter's payload, 422.
    """
    if not _matches(project, PROJECT_ID):
        raise invalid('Invalid project id')
    if not _matches(inviter, USER_ID):
        raise invalid('Invalid inviter')
    if not _plain_line(inviter_name, ID_MAX):
        raise invalid('The inviter\'s name must be 1-%d characters in one line' % ID_MAX)
    label = check_label(label, service.state)
    if not _matches(interview_id, INTERVIEW_ID):
        raise invalid('Invalid interview id')
    if not _count(ttl, MIN_TTL) or ttl > MAX_TTL:
        raise invalid('The link\'s life must be a whole number of seconds from %d to %d; the default is %d'
                      % (MIN_TTL, MAX_TTL, DEFAULT_TTL))
    if check_code_hash is not None and (not _matches(check_code_hash, CHECK_CODE_HASH)
                                        or needs_rehash(check_code_hash)):
        raise invalid('Invalid check code hash')
    if reissued_from is not None and not _matches(reissued_from, LINK_ID):
        raise invalid('Invalid link id in reissued_from')
    state = service.state
    links = state.get('interview_links')
    links = links if isinstance(links, dict) else {}
    while True:
        link_id = new_link_id()
        if all(not isinstance(record, dict) or record.get('id') != link_id for record in links.values()):
            break
    token = new_token()
    raw = service._raw_now()
    moment = service._expiry_now()
    record = {
        'schema_version': SCHEMA_VERSION, 'id': link_id, 'project': project, 'inviter': inviter,
        'label': label, 'interview_id': interview_id,
        'created_at': now_iso(service._now()), 'created_raw': raw, 'issued_at': moment, 'issued_raw': raw,
        'ttl': ttl, 'expires_at': moment + ttl,
        'check_code_hash': check_code_hash, 'check_code_misses': 0, 'state': 'pending',
        'bound_at': None, 'bound_session_hash': None, 'bound_csrf': None, 'bound_from': None,
        'bound_issued_at': None, 'bound_issued_raw': None, 'bound_ttl': None,
        'bind_nonce_hash': None, 'bind_nonce_until': None,
        'binding_confirmed_by': None, 'binding_confirmed_at': None, 'binding_confirmed_how': None,
        'interviewer_agent_id': None, 'interviewer_credential_id': None, 'consenting_owner': None,
        'consented_at': None,
        'confirmed_summary_sequence': None, 'confirmed_drafts_digest': None, 'items_complete_at': None,
        'recovery_fault_at': None, 'reissued_from': reissued_from,
        'finished_at': None, 'revoked_by': None, 'revoked_at': None,
    }
    return check_record(record), token


def status(service, record, moment=None):
    """``pending``, ``bound``, ``finished``, ``revoked`` or ``expired``.

    What was done to a link is answered as it was kept. A pending link is expired when its life has
    passed on either clock, as an invite is (``invites.status``); a bound link is not ended by the
    life it had before it bound, which is why its session carries its own.
    """
    state = record.get('state')
    if state != 'pending':
        return state
    moment = service._expiry_now() if moment is None else moment
    if service._expired(moment, expires_at=record.get('expires_at'), issued_raw=record.get('issued_raw'),
                        lifetime=record.get('ttl')):
        return 'expired'
    return 'pending'


# -- what a member does with a link (slice 1, step 2) --------------------------------------------------
#
# Every function below is called from a route of ``http_service`` inside ``Service._mutate`` (the
# writes) or takes ``store.lock`` itself (the reads), so a link is made, ended or re-issued under
# the lock the authority check that allowed it was made under, as an invite is. An interview's
# folder is written in the same stretch of code as its link record: the folder first, then the
# record in one ``Service._widening``, and a failed save takes both back (``_file_link``).

#: Q2's ONE named default: a new link needs a check code unless its inviter says it is handed over
#: in person (``check_code: false``). A re-issue and a "Start again" need one whatever this says.
#: To change the default, change this value; the tests pin both settings.
CHECK_CODE_DEFAULT = True
#: Q3: whether a guest is shown the WHOLE brief. False: the guest sees the intro, and what the
#: interviewer chooses to ask.
WHOLE_BRIEF_VISIBLE_TO_GUEST = False

INTERVIEW_LINKS_OFF = ('Interview links are switched off on this installation. An operator turns them on '
                       'with "interview_links_enabled": true in deployment.private.json.')
PERSON_ONLY = ('Only a person signed in to the web page can make, list, read or act on an interview '
               'link; an agent or worker credential cannot.')
NOT_A_READER = 'Only the inviter of an interview and the project\'s coordinators and owners can read it.'
NOT_YOURS_TO_END = 'Only the inviter of a link, or a coordinator or owner of the project, can end it.'
NOT_YOURS_TO_CONFIRM = 'Only the inviter of a link can confirm who bound it: they are the one who knows the guest.'
ARCHIVED = ('The project is archived: no interview link is made for it. Its interviews stay readable, '
            'and a link can still be revoked.')
CLOSED = ('This interview is closed for good: its link was used by someone else. "Start again for %s" '
          'makes a new interview and a new link.')
ENDED = 'This link is %s already; there is nothing to do.'
NOT_BOUND = 'This link has not been used yet: there is nobody to confirm.'
FINISHED_LINK = 'A finished interview takes no new link. Start a new interview instead.'
HAS_A_LINK = 'This interview has a live link already: name it in link_id to re-issue it, or revoke it first.'
NOT_CLOSED = 'Only an interview that was closed for good is started again; this one is %s.'
TOO_MANY_PENDING = ('Too many pending interview links: at most %d for one person and %d in all; '
                    'revoke some first.')
SHOWN_ONCE = ('This link is a key to one interview: anyone who holds it can open it. Send it to that '
              'person only, by a private channel. It is shown only now.')
CODE_SHOWN_ONCE = ('Tell the check code to the guest by another way than the link (in person, or by '
                   'phone). It is shown only now.')
WAS_SHOWN_ONCE = ('The link was shown once, when it was made; it cannot be shown again. Re-issue it '
                  'if it was lost.')

#: Pending (unbound) links per inviter and in all projects. Lower than an invite's 50 and 500: each
#: link is a live way into an interview.
PENDING_MAX_PER_INVITER = 20
PENDING_MAX_TOTAL = 200
#: Open (bound, unfinished) interviews per project. Held where a link binds (step 3).
OPEN_MAX_PER_PROJECT = 30
#: The link's life before it binds, in hours.
DEFAULT_TTL_HOURS = DEFAULT_TTL // 3600
MIN_TTL_HOURS = MIN_TTL // 3600
MAX_TTL_HOURS = MAX_TTL // 3600

#: What each write route takes in its body.
CREATE_FIELDS = ('label', 'intro', 'ttl_hours', 'check_code')
LINK_FIELDS = ('link_id',)
REISSUE_FIELDS = ('link_id', 'ttl_hours')
START_AGAIN_FIELDS = ('ttl_hours',)


def _off():
    error = HttpError(403, 'interview_links_disabled', INTERVIEW_LINKS_OFF)
    error.nothing_done = True
    return error


def require_enabled(enabled):
    """Refuse unless the installation's switch is on (403, ``interview_links_disabled``)."""
    if enabled is not True:
        raise _off()


def _person(service, principal):
    if principal is None or principal.via != 'session' or principal.agent_id or principal.credential_id:
        raise forbidden(PERSON_ONLY)


def _refused(error):
    """A store refusal as the service's answer."""
    return HttpError(error.status, error.code, str(error))


def _name_of(service, user_id):
    """A user's display name, username or id; one of the service's own names (``RESTORE``...) as it is."""
    user = service.state['users'].get(user_id) or {}
    return user.get('display_name') or user.get('username') or user_id


def _folder_actor(service, principal):
    return {'id': principal.user_id, 'name': str(_name_of(service, principal.user_id))[:200]}


def _check_interview(interview_id):
    try:
        return interview_store.check_interview_id(interview_id)
    except interview_store.Refusal as error:
        raise _refused(error) from None


def _meta(folder, interview_id):
    """The interview's record: 404 when its folder has none, 500 when it cannot be read."""
    try:
        return interview_store.read_interview(folder, interview_id)
    except interview_store.Refusal as error:
        raise _refused(error) from None


def _intro(value):
    try:
        return interview_store.check_text(value.strip() if isinstance(value, str) else value,
                                          interview_store.INTRO_MAX, 'An intro')
    except interview_store.Refusal as error:
        raise _refused(error) from None


def links(service):
    """Every stored link record that passes ``check_record``, keyed by its token's hash.

    A record that fails is no link (``check_record``): it is skipped here, so it is never listed,
    read, bound or ended by id. (Its audit line comes with the throttled audit, step 4.)
    """
    kept = service.state.get('interview_links')
    if not isinstance(kept, dict):
        return {}
    out = {}
    for digest, record in kept.items():
        try:
            out[digest] = check_record(record)
        except ValueError:
            continue
    return out


def _of_interview(records, project_id, interview_id):
    """The interview's links in ``project_id``, newest first (creation order breaks same-second ties)."""
    found = [(number, record) for number, record in enumerate(records.values())
             if record['project'] == project_id and record['interview_id'] == interview_id]
    found.sort(key=lambda pair: (pair[1]['created_raw'], pair[0]), reverse=True)
    return [record for _number, record in found]


def _find_link(service, project_id, interview_id, link_id):
    """The link ``link_id`` of interview ``interview_id`` in ``project_id`` and its key in the state:
    422 for a malformed id, 404 for one that is unknown or of another interview or project. (Lock held.)"""
    try:
        interview_store.check_link_id(link_id)
    except interview_store.Refusal as error:
        raise _refused(error) from None
    for digest, record in links(service).items():
        if record['id'] == link_id:
            if record['project'] != project_id or record['interview_id'] != interview_id:
                break
            return digest, record
    raise not_found('Interview link not found')


def _holds_invite(service, principal, project_id):
    """(Lock held, authority refreshed.) Whether the caller holds ``interviews.invite`` here: a
    coordinator, an owner or a superuser."""
    try:
        service._check_authority_locked(principal, project_id, CAP_INTERVIEWS_INVITE)
    except HttpError as error:
        if error.status == 403:
            return False
        raise
    return True


def _check_open_project(project):
    """(Lock held.) No link is made in an archived project; reading and revoking stay open."""
    if project.get('archived'):
        raise conflict(ARCHIVED)


def can_read_interview(service, principal, project_id, interview, links_of_it=()):
    """Q4's ONE reader rule: whether ``principal`` may read the interview ``interview`` describes.

    A person's session only. The project's coordinators and owners (and a superuser) read every
    interview of the project. Anyone else who may read the project reads the interviews they
    invited: ``links_of_it`` are the interview's link records (looked up when none are given), and
    the caller is an inviter when one names them, or when the interview's record says they made it
    (a pruned link record, or a re-issue by someone else, takes no right away). Raises the
    authority refusal (401, 403, 404) for a caller who may not read the project at all; answers
    False for a member who may, but did not invite.
    """
    _person(service, principal)
    with service.store.lock:
        service._refresh_authority(principal)
        if _holds_invite(service, principal, project_id):
            return True
        service._check_authority_locked(principal, project_id, CAP_READ)
        if interview.get('created_by') == principal.user_id:
            return True
        records = links_of_it or _of_interview(links(service), project_id, interview['id'])
        return any(record['inviter'] == principal.user_id for record in records)


def link_view(service, record, moment=None):
    """A link as its inviter (or a coordinator) sees it. Never the token, its hash, the guest
    session's hash or CSRF value, the bind nonce's hash, or the check code's hash."""
    state_now = status(service, record, moment)
    confirmed_by = record['binding_confirmed_by']
    revoked_by = record['revoked_by']
    return {
        'id': record['id'], 'interview_id': record['interview_id'], 'state': state_now,
        'label': record['label'], 'inviter': record['inviter'],
        'inviter_name': _name_of(service, record['inviter']),
        'created_at': record['created_at'], 'ttl_hours': record['ttl'] // 3600,
        'check_code_needed': record['check_code_hash'] is not None,
        'bound_at': record['bound_at'], 'bound_from': record['bound_from'],
        'binding_confirmed_by': confirmed_by,
        'binding_confirmed_by_name': _name_of(service, confirmed_by) if confirmed_by else None,
        'binding_confirmed_at': record['binding_confirmed_at'],
        'binding_confirmed_how': record['binding_confirmed_how'],
        'reissued_from': record['reissued_from'], 'finished_at': record['finished_at'],
        'revoked_at': record['revoked_at'], 'revoked_by': revoked_by,
        'revoked_by_name': _name_of(service, revoked_by) if revoked_by else None,
        # Whether the guest's session is live: a bound link whose session has not ended.
        'session': state_now == 'bound' and record['bound_session_hash'] is not None,
        'interviewer': None,
    }


def interview_view(service, interview, records=None, moment=None):
    """An interview as its inviter (or a coordinator) sees it, with its links newest first."""
    records = links(service) if records is None else records
    confirmed_by = interview['binding_confirmed_by']
    return {
        'id': interview['id'], 'label': interview['label'], 'intro': interview['intro'],
        'state': interview['state'], 'created_at': interview['created_at'],
        'created_by': interview['created_by'], 'inviter_name': interview['inviter_name'],
        'brief': interview['brief'], 'points': list(interview['points']),
        'binding_confirmed_by': confirmed_by,
        'binding_confirmed_by_name': _name_of(service, confirmed_by) if confirmed_by else None,
        'binding_confirmed_at': interview['binding_confirmed_at'],
        'binding_confirmed_how': interview['binding_confirmed_how'],
        'reissued_from': interview['reissued_from'], 'last_sequence': interview['last_sequence'],
        'links': [link_view(service, record, moment)
                  for record in _of_interview(records, interview['project'], interview['id'])],
    }


def _ttl_hours(value):
    """The link's life in hours: the default when absent, a whole number from the minimum to the maximum."""
    if value is None:
        return DEFAULT_TTL_HOURS
    if type(value) is not int or not MIN_TTL_HOURS <= value <= MAX_TTL_HOURS:
        raise invalid('The link\'s life is a whole number of hours from %d to %d; the default is %d.'
                      % (MIN_TTL_HOURS, MAX_TTL_HOURS, DEFAULT_TTL_HOURS))
    return value


def _check_code_wanted(value):
    """Q2: the check code is on unless the inviter says otherwise; absent reads the one default."""
    if value is None:
        return CHECK_CODE_DEFAULT
    if value is True or value is False:
        return value
    raise invalid('Send check_code as true or false: true means the link also needs the six-digit code '
                  'you are shown; false means you are handing the link over in person.')


def new_check_code():
    """A fresh six-digit check code, and the slow hash the record keeps of it."""
    code = '%06d' % secrets.randbelow(1000000)
    return code, hash_password(code)


def _pending(service, user_id):
    """(This person's pending links, everyone's), by ``status`` across all projects. (Lock held.)"""
    moment = service._expiry_now()
    mine = total = 0
    for record in links(service).values():
        if status(service, record, moment) == 'pending':
            total += 1
            mine += record['inviter'] == user_id
    return mine, total


def _check_pending_caps(service, user_id, *, replacing=None):
    mine, total = _pending(service, user_id)
    if replacing is not None and status(service, replacing) == 'pending':
        total -= 1
        if replacing['inviter'] == user_id:
            mine -= 1
    if mine >= PENDING_MAX_PER_INVITER or total >= PENDING_MAX_TOTAL:
        raise conflict(TOO_MANY_PENDING % (PENDING_MAX_PER_INVITER, PENDING_MAX_TOTAL))


def _make_interview(service, principal, folder, label, intro, *, interview_from=None):
    """The interview's folder, its record and its index entry."""
    try:
        return interview_store.create(folder, _folder_actor(service, principal), label, intro,
                                      reissued_from=interview_from, created_at=now_iso(service._now()))
    except interview_store.Refusal as error:
        raise _refused(error) from None


def _take_back(folder, interview):
    """The folder of an interview whose link was never kept, and its index entry."""
    try:
        shutil.rmtree(interview_store.interview_dir(folder, interview['id']), ignore_errors=True)
        index = interview_store.rebuild_index(folder, tolerant=True)
        interview_store.write_index(folder, index)
    except Exception:
        pass


def _file_link(service, principal, project_id, label, interview_id, *, ttl_hours, with_code,
               link_from=None):
    """A new pending link for ``interview_id``, filed in one widening. Returns ``(record, token, code)``.

    The caller holds ``store.lock``. ``link_from`` names the link a re-issue follows, if any.
    """
    code, code_hash = new_check_code() if with_code else (None, None)
    record, token = new_record(service, project=project_id, inviter=principal.user_id,
                               inviter_name=str(_name_of(service, principal.user_id))[:ID_MAX], label=label,
                               interview_id=interview_id, ttl=ttl_hours * 3600, check_code_hash=code_hash,
                               reissued_from=link_from)
    digest = token_hash(token)
    state = service.state
    with service._widening() as change:
        # A link whose save failed is taken back: its token was never handed out (kittrial-5bb.487).
        if not isinstance(state.get('interview_links'), dict):
            change.remember(state, 'interview_links')
            state['interview_links'] = {}
        change.created(state['interview_links'], digest)
        state['interview_links'][digest] = record
        change.save()
    return record, token, code


def _answer(service, interview, record, token, code, *, shown):
    """The answer to a create, a re-issue or a "Start again": the token and the check code when they
    are shown (never again afterwards), and what a retry of the same request is told instead."""
    body = {'interview': interview_view(service, interview), 'link': link_view(service, record)}
    if shown:
        path = '/#/interview/' + token
        body.update(token=token, token_available=True, path=path,
                    url=(service.public_url + path) if service.public_url else None,
                    check_code=code, note=SHOWN_ONCE + (' ' + CODE_SHOWN_ONCE if code is not None else ''))
    else:
        body.update(token_available=False, note=WAS_SHOWN_ONCE)
    return body


def _ended(service, record, principal):
    """Revoke ``record`` by ``principal``: its guest session and the bind nonce go with it. (Lock held.)"""
    record['state'] = 'revoked'
    record['revoked_at'] = now_iso(service._now())
    record['revoked_by'] = principal.user_id
    record['bound_session_hash'] = None
    record['bound_csrf'] = None
    record['bind_nonce_hash'] = None
    record['bind_nonce_until'] = None
    return check_record(record)


def _may_end(service, principal, project_id, record):
    """(Lock held, authority refreshed.) Revoke and "Not them": the inviter, or one who holds
    ``interviews.invite`` here."""
    if record['inviter'] != principal.user_id and not _holds_invite(service, principal, project_id):
        raise forbidden(NOT_YOURS_TO_END)


def create(service, principal, project_id, folder, payload, *, enabled, usable=None):
    """Make an interview and its one link. The token and the check code are in the public answer only;
    the stored answer, which a retry of the same request gets, has neither.

    In order: the switch, the payload's life and check code, the authority, an open project, the
    label (no account's name) and the intro, the pending caps; then the interview's folder and, in
    one widening, the link record. A failed save takes both back.
    """
    _person(service, principal)
    require_enabled(enabled)
    ttl_hours = _ttl_hours(payload.get('ttl_hours'))
    with_code = _check_code_wanted(payload.get('check_code'))
    with service.store.lock:
        service._refresh_authority(principal)
        project, _role = service._check_authority_locked(principal, project_id, CAP_INTERVIEWS_INVITE)
        _check_open_project(project)
        if usable is not None:
            usable(project_id)
        label = check_label(payload.get('label'), service.state)
        intro = _intro(payload.get('intro'))
        _check_pending_caps(service, principal.user_id)
        interview = _make_interview(service, principal, folder, label, intro)
        try:
            record, token, code = _file_link(service, principal, project_id, label, interview['id'],
                                             ttl_hours=ttl_hours, with_code=with_code)
        except BaseException:
            _take_back(folder, interview)
            raise
        shown = _answer(service, interview, record, token, code, shown=True)
        return shown, _answer(service, interview, record, token, code, shown=False)


def list_for(service, principal, project_id, folder, *, enabled):
    """The project's interviews the caller may read, newest first, and what the panel needs to know.

    Open while the switch is off (``off_sentence`` says so): a coordinator or owner lists every
    interview of the project, anyone else who may read the project lists the ones they invited
    (:func:`can_read_interview`). An interview whose record cannot be read is left out; a
    coordinator or owner finds its id in ``damaged``.
    """
    _person(service, principal)
    with service.store.lock:
        service._refresh_authority(principal)
        service._check_authority_locked(principal, project_id, CAP_READ)
        may_invite = _holds_invite(service, principal, project_id)
        records = links(service)
        mine, total = _pending(service, principal.user_id)
        # The records are kept in the order they were made (the state's own order), which is the one
        # clock-stamp-free "newest" an interview has: its newest link's place in that order.
        newest = {}
        for number, record in enumerate(records.values()):
            if record['project'] == project_id:
                newest[record['interview_id']] = number
    moment = service._expiry_now()
    try:
        ids = interview_store.list_ids(folder)
    except interview_store.Refusal as error:
        raise _refused(error) from None
    items, damaged = [], []
    for interview_id in ids:
        try:
            interview = interview_store.read_interview(folder, interview_id)
        except interview_store.Refusal as error:
            damaged.append({'id': interview_id, 'problem': str(error)})
            continue
        if not can_read_interview(service, principal, project_id, interview,
                                  links_of_it=_of_interview(records, project_id, interview_id)):
            continue
        items.append(interview_view(service, interview, records, moment))
    # Newest first: by the interview's newest link, then by the interview's own time; an interview
    # without any link record is older than every interview that has one.
    items.sort(key=lambda view: (newest.get(view['id'], -1), view['created_at']), reverse=True)
    return {
        'enabled': enabled is True, 'off_sentence': None if enabled is True else INTERVIEW_LINKS_OFF,
        'items': items, 'damaged': damaged if may_invite else [], 'may_invite': may_invite,
        'check_code_default': CHECK_CODE_DEFAULT,
        'default_ttl_hours': DEFAULT_TTL_HOURS, 'min_ttl_hours': MIN_TTL_HOURS,
        'max_ttl_hours': MAX_TTL_HOURS,
        'pending': {'mine': mine, 'mine_limit': PENDING_MAX_PER_INVITER,
                    'all': total, 'all_limit': PENDING_MAX_TOTAL},
        'generated_at': now_iso(service._now()),
    }


def read(service, principal, project_id, folder, interview_id, since, limit):
    """One interview: its record, the lines from ``since`` on (at most ``limit``), the open question and
    the last sequence. Only a reader (:func:`can_read_interview`); anyone else who may read the
    project gets 403 ``NOT_A_READER``."""
    _person(service, principal)
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        records = links(service)
        interview = _meta(folder, interview_id)
        if not can_read_interview(service, principal, project_id, interview,
                                  links_of_it=_of_interview(records, project_id, interview_id)):
            raise forbidden(NOT_A_READER)
        try:
            lines = interview_store.load_lines(folder, interview_id)
        except interview_store.Refusal as error:
            raise _refused(error) from None
        moment = service._expiry_now()
        return {
            'interview': interview_view(service, interview, records, moment),
            'lines': lines[since:since + limit],
            'open_question': interview_store.open_question(lines),
            'last_sequence': interview['last_sequence'],
        }


def revoke(service, principal, project_id, interview_id, link_id):
    """End a link: its inviter, or a coordinator or owner. The guest's session ends with it.

    The interview's folder is not touched and the switch is not read: stopping an interview is a
    safety action, open while interview links are switched off. A link that is not live (revoked,
    finished, or expired before it bound) is refused 409: there is nothing to end.
    """
    _person(service, principal)
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        service._check_authority_locked(principal, project_id, CAP_READ)
        _digest, record = _find_link(service, project_id, interview_id, link_id)
        _may_end(service, principal, project_id, record)
        state_now = status(service, record)
        if state_now not in ('pending', 'bound'):
            raise conflict(ENDED % state_now)
        _ended(service, record, principal)
        # A narrowing: kept in memory if the save fails, as every revocation is (kittrial-5bb.487).
        service._save_narrowing()
        return {'link': link_view(service, record)}


def not_them(service, principal, project_id, folder, interview_id, link_id):
    """"Not them: revoke": the interview is closed for good FIRST, then the link is revoked.

    A link someone else bound is a link whose interview must never take the guest's answers, so the
    folder is closed before anything else is written; when the folder cannot be closed nothing is.
    A link that has not bound has nobody to refuse (409); one that ended is refused like ``revoke``.
    """
    _person(service, principal)
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        service._check_authority_locked(principal, project_id, CAP_READ)
        _digest, record = _find_link(service, project_id, interview_id, link_id)
        _may_end(service, principal, project_id, record)
        state_now = status(service, record)
        if state_now == 'pending':
            raise conflict(NOT_BOUND)
        if state_now != 'bound':
            raise conflict(ENDED % state_now)
        try:
            interview_store.close(folder, interview_id)
        except interview_store.Refusal as error:
            raise _refused(error) from None
        _ended(service, record, principal)
        service._save_narrowing()
        return {'link': link_view(service, record)}


def reissue(service, principal, project_id, folder, interview_id, payload, *, enabled, usable=None):
    """A new link for an open interview, and the old one revoked with its guest session.

    ``link_id`` names the link to replace: it must belong to this interview, may be pending, bound,
    expired or revoked already, and may not be finished (409). When another link of the interview
    is live, or when ``link_id`` is absent and the interview has a live link, 409: a link is replaced,
    never added beside a live one. The re-issuer becomes the inviter of the new link; its check
    code is needed whatever the default says. The old link ends and is saved first (a narrowing,
    kept if that save fails), then the new link is filed (a widening, taken back if that save
    fails): the old link is dead whatever happens, and a new token is handed out only when its
    record is on disk.
    """
    _person(service, principal)
    require_enabled(enabled)
    ttl_hours = _ttl_hours(payload.get('ttl_hours'))
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        project, _role = service._check_authority_locked(principal, project_id, CAP_INTERVIEWS_INVITE)
        _check_open_project(project)
        if usable is not None:
            usable(project_id)
        interview = _meta(folder, interview_id)
        if interview['state'] != 'open':
            raise conflict(CLOSED % interview['label'])
        records = links(service)
        old = None
        if payload.get('link_id') is not None:
            old = _find_link(service, project_id, interview_id, payload['link_id'])[1]
            if status(service, old) == 'finished':
                raise conflict(FINISHED_LINK)
        for other in _of_interview(records, project_id, interview_id):
            if other is not old and status(service, other) in ('pending', 'bound'):
                raise conflict(HAS_A_LINK)
        label = check_label(interview['label'], service.state)
        _check_pending_caps(service, principal.user_id, replacing=old)
        if old is not None and status(service, old) in ('pending', 'bound'):
            _ended(service, old, principal)
            service._save_narrowing()
        record, token, code = _file_link(service, principal, project_id, label, interview_id,
                                         ttl_hours=ttl_hours, with_code=True,
                                         link_from=old['id'] if old is not None else None)
        shown = _answer(service, interview, record, token, code, shown=True)
        return shown, _answer(service, interview, record, token, code, shown=False)


def start_again(service, principal, project_id, folder, interview_id, payload, *, enabled, usable=None):
    """"Start again for LABEL": a new interview with a closed one's label and intro, and a new link
    that needs a check code whatever the default says (design 1.6).

    The label is checked again, as names may have changed since. The new interview's record names
    the old one in ``reissued_from``; its link is a first link, not a re-issue.
    """
    _person(service, principal)
    require_enabled(enabled)
    ttl_hours = _ttl_hours(payload.get('ttl_hours'))
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        project, _role = service._check_authority_locked(principal, project_id, CAP_INTERVIEWS_INVITE)
        _check_open_project(project)
        if usable is not None:
            usable(project_id)
        old = _meta(folder, interview_id)
        if old['state'] != 'closed':
            raise conflict(NOT_CLOSED % old['state'])
        label = check_label(old['label'], service.state)
        _check_pending_caps(service, principal.user_id)
        interview = _make_interview(service, principal, folder, label, old['intro'], interview_from=interview_id)
        try:
            record, token, code = _file_link(service, principal, project_id, label, interview['id'],
                                             ttl_hours=ttl_hours, with_code=True)
        except BaseException:
            _take_back(folder, interview)
            raise
        shown = _answer(service, interview, record, token, code, shown=True)
        return shown, _answer(service, interview, record, token, code, shown=False)


def confirm_binding(service, principal, project_id, folder, interview_id, link_id, *, enabled):
    """"That was them": the inviter confirms that the person who bound the link is the guest.

    The inviter only (403 ``NOT_YOURS_TO_CONFIRM`` for anyone else): they are the one who knows
    the guest. A link that has not bound has nobody to confirm (409), and one that ended is refused
    like ``revoke``. The interview's folder is written first; when the link record's save fails the
    folder is written back, so the two never disagree. Confirming again changes nothing.
    """
    _person(service, principal)
    require_enabled(enabled)
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        project, _role = service._check_authority_locked(principal, project_id, CAP_INTERVIEWS_INVITE)
        _check_open_project(project)
        digest, record = _find_link(service, project_id, interview_id, link_id)
        if record['inviter'] != principal.user_id:
            raise forbidden(NOT_YOURS_TO_CONFIRM)
        state_now = status(service, record)
        if state_now == 'pending':
            raise conflict(NOT_BOUND)
        if state_now != 'bound':
            raise conflict(ENDED % state_now)
        if record['binding_confirmed_at'] is None:
            confirmed_at = now_iso(service._now())
            try:
                prior, _updated = interview_store.confirm_binding(folder, interview_id, principal.user_id,
                                                                  confirmed_at)
            except interview_store.Refusal as error:
                raise _refused(error) from None
            try:
                with service._widening() as change:
                    change.remember(service.state['interview_links'], digest)
                    record['binding_confirmed_by'] = principal.user_id
                    record['binding_confirmed_at'] = confirmed_at
                    record['binding_confirmed_how'] = 'button'
                    check_record(record)
                    change.save()
            except BaseException:
                if prior is not None:
                    try:
                        interview_store.write_interview(folder, prior)
                    except Exception:
                        pass
                raise
        return {'link': link_view(service, record)}
