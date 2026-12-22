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
confirm the binding, each under ``store.lock``. The third part (step 3) is the guest's: the view,
the bind (TLS, the configured public origin, the check code, one widening) and the guest route
family behind its one entry point, ``guest_request``.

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
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('interview_links.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import math
import re
import secrets
import shutil
from contextlib import contextmanager
from datetime import datetime

import interview_store
from http_auth import (AUDIT_LIMIT, HttpError, address_group, conflict, forbidden, hash_password, invalid, needs_rehash,
                       new_token, not_found, now_iso, token_hash, verify_password)
from http_authority import CAP_INTERVIEWS_INVITE, CAP_READ, ROLE_CAPABILITIES, is_fenced
from rooms import _timestamp
from server_address import origin_form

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
ENDED_KEEP_SECONDS = 90 * 86400
ENDED_KEEP_LIMIT = 500

STATES = ('pending', 'bound', 'finished', 'revoked', 'expired')
UNBOUND = ('pending', 'expired')
BINDING_HOW = interview_store.BINDING_HOW
#: Who ended a link when no account did. The notice reads the string; there is no extra field.
RESTORE = '(restore)'
ROLLBACK = '(upgrade after rollback)'
CHECK_CODE = '(check code)'
RECHECK = 're-check: '
RECHECK_ARCHIVED = RECHECK + 'project archived'
RECHECK_UNUSABLE = RECHECK + 'project unusable'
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
    return value in (RESTORE, ROLLBACK, CHECK_CODE) or (value.startswith(RECHECK) and _plain_line(value, ID_MAX))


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
    # Check only the stored scrypt form at read time: raising the kit's hash floor must not make
    # existing check-code links unreadable (new_record still holds freshly issued codes to the floor).
    require(record['check_code_hash'] is None or _matches(record['check_code_hash'], CHECK_CODE_HASH),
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
NO_LIVE_LINK = ('This interview has no live link: its link was revoked, or expired before it was used. '
                'Re-issue the link to go on.')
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


def interview_lock(folder, interview_id):
    """The interview's outer item-decision lock. The caller checks reader authority first."""
    from http_authority import file_lock

    try:
        path = interview_store.interview_dir(folder, interview_id) / interview_store.LOCK
    except interview_store.Refusal as error:
        raise _refused(error) from None
    if path.is_symlink():
        raise HttpError(500, 'damaged', 'The interview lock is a symlink; refusing to use it.')
    return file_lock(path)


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


def check_post_target(service, project_id, interview):
    """(``store.lock`` held.) The re-check of an interviewer post (ack, note, summary) in the same
    critical section as its line append (kittrial-5bb.673 C3): the interview is open and one of its
    links is live (pending or bound). A revoke, a "Not them" or an expiry that lands after a route's
    first check is seen here, and nothing is appended. A finished link is refused before this
    (``FINISHED_LINK``) by the route's own check.

    Returns the live link's id, decided at ONE reading of the clock. The route writes an ack or a
    summary in that link's session (``session_link``; r3, Codex R2-04) and reads no clock again: a
    second reading at the write could find the link expired in between and write a line that names
    no session, which ``guest_messages`` would show to the next link's guest (kittrial-5bb.673 r4,
    n1). A link that expires after this decision does not change the session the line is written in."""
    if interview['state'] != 'open':
        raise conflict(CLOSED % interview['label'])
    moment = service._expiry_now()
    live = next((record['id'] for record in _of_interview(links(service), project_id, interview['id'])
                 if status(service, record, moment) in ('pending', 'bound')), None)
    if live is None:
        raise conflict(NO_LIVE_LINK)
    return live


def can_read_interview(service, principal, project_id, interview, links_of_it=()):
    """Q4's ONE reader rule: whether ``principal`` may read the interview ``interview`` describes.

    A person's session only. The project's coordinators and owners (and a superuser) read every
    interview of the project. Anyone else who may read the project reads the interviews they
    invited or consented to run: ``links_of_it`` are the interview's link records (looked up when none are given), and
    the caller is an inviter when one names them, or when the interview's record says they made it
    (a pruned link record, or a re-issue by someone else, takes no right away). Raises the
    authority refusal (401, 403, 404) for a caller who may not read the project at all; answers
    False for any other member.
    """
    _person(service, principal)
    with service.store.lock:
        service._refresh_authority(principal)
        if _holds_invite(service, principal, project_id):
            return True
        service._check_authority_locked(principal, project_id, CAP_READ)
        if principal.user_id == interview.get('created_by'):
            return True
        records = links_of_it or _of_interview(links(service), project_id, interview['id'])
        return any(record['project'] == project_id and record['interview_id'] == interview['id']
                   and principal.user_id in (record['inviter'], record.get('consenting_owner'))
                   for record in records)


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
        _prune_links(service, change=change)
        change.save()
    return record, token, code


def _bound_session_expired_absolute(service, record, moment=None):
    """Whether a bound link's guest session has passed its absolute life on either clock."""
    if record.get('state') != 'bound':
        return False
    moment = service._expiry_now() if moment is None else moment
    return service._expired(moment, expires_at=record['bound_issued_at'] + record['bound_ttl'],
                            issued_raw=record['bound_issued_raw'], lifetime=record['bound_ttl'])


def _prune_links(service, *, change=None):
    """Prune old ended links without opening an interview or discarding an incomplete receipt."""
    ended = []
    raw, moment = service._raw_now(), service._expiry_now()
    for digest, record in links(service).items():
        state = status(service, record, moment)
        if state == 'finished' and record['items_complete_at'] is None:
            continue
        if state in ('revoked', 'finished'):
            stamp = record['revoked_at'] or record['finished_at']
            age_from = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
        elif state == 'expired':
            age_from = min(raw, record['issued_raw'] + record['ttl'])
        elif state == 'bound' and _bound_session_expired_absolute(service, record, moment):
            age_from = min(raw, record['bound_issued_raw'] + record['bound_ttl'])
        else:
            continue
        ended.append((age_from, digest))
    ended.sort(reverse=True)
    records = service.state.get('interview_links', {})
    for index, (stamp, digest) in enumerate(ended):
        if index >= ENDED_KEEP_LIMIT or raw - stamp >= ENDED_KEEP_SECONDS:
            if change is not None:
                change.remember(records, digest)
            del records[digest]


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
    return _end_by(service, record, principal.user_id)


def _end_by(service, record, by):
    """Revoke ``record`` with ``by`` as its ``revoked_by`` (an account's id, or one of the service's own
    names, ``_actor``): its guest session and the bind nonce go with it. (Lock held.)"""
    return _end_record(record, by, now_iso(service._now()))


def _end_record(record, by, when):
    record['state'] = 'revoked'
    record['revoked_at'] = when
    record['revoked_by'] = by
    record['bound_session_hash'] = None
    record['bound_csrf'] = None
    record['bind_nonce_hash'] = None
    record['bind_nonce_until'] = None
    return check_record(record)


def _offline_map(document, key):
    value = document.get(key, {})
    if not isinstance(value, dict) or any(not isinstance(row, dict) for row in value.values()):
        raise ValueError('The HTTP state has a damaged %s map. Nothing was changed.' % key)
    return value


def validate_maintenance(document):
    """Validate the maps an offline interview operation may narrow, before a restore begins."""
    for key in ('agents', 'credentials', 'fenced_credentials', 'coordinator_grants', 'release_grants'):
        _offline_map(document, key)
    links_map = document.get('interview_links', {})
    if not isinstance(links_map, dict):
        raise ValueError('The HTTP state has a damaged interview_links map. Nothing was changed.')
    if not isinstance(document.get('audit', []), list):
        raise ValueError('The HTTP state has a damaged audit list. Nothing was changed.')


def _quarantine_unreadable_links(document, result, *, when=None):
    """Remove unreadable link records so they never block restore or rollback, naming each one."""
    records = document.get('interview_links', {})
    valid = {}
    for digest, record in list(records.items()):
        try:
            valid[digest] = check_record(record)
        except ValueError as error:
            del records[digest]
            link_id = (record.get('id') if isinstance(record, dict) and isinstance(record.get('id'), str)
                       and record['id'].strip() else None)
            entry = {'key': str(digest), 'id': link_id, 'reason': str(error)}
            result['quarantined'].append(entry)
            if when is not None:
                document.setdefault('audit', []).append({
                    'time': when, 'action': 'interviews.quarantined', 'outcome': 'committed',
                    'project_id': None, 'request_id': None, 'user_id': None, 'actor': None,
                    'credential_id': None,
                    'reason': 'key=%s id=%s %s' % (str(digest)[:12], link_id or 'unknown', str(error)[:120])})
    if when is not None and result['quarantined']:
        del document['audit'][:-AUDIT_LIMIT]
    return valid


def _narrow_interviewers(document, result, *, clear_grants):
    flagged = {agent for agent, row in document.get('agents', {}).items() if row.get('interviews') is True}
    for agent in sorted(flagged):
        row = document['agents'][agent]
        if row.get('enabled') is not False or (clear_grants and row.get('projects') != []):
            result['agents'].append(agent)
        row['enabled'] = False
        if clear_grants:
            row['projects'] = []
    for credential, row in document.get('credentials', {}).items():
        agent = row.get('agent_id')
        if isinstance(agent, str) and agent in flagged and row.get('revoked') is not True:
            row['revoked'] = True
            result['credentials'].append(credential)
    if clear_grants:
        for kind in ('coordinator_grants', 'release_grants'):
            grants = document.get(kind, {})
            for project, holders in list(grants.items()):
                removed = sorted(flagged.intersection(holders))
                for agent in removed:
                    del holders[agent]
                    result['grants'].append({'kind': kind, 'project': project, 'agent': agent})
                if removed and not holders:
                    del grants[project]


def prepare_downgrade(document, *, now=None):
    """Disable flagged agents and revoke their ordinary credentials before running an older kit."""
    validate_maintenance(document)
    result = {'links': [], 'credentials': [], 'agents': [], 'grants': [], 'quarantined': []}
    _quarantine_unreadable_links(document, result, when=now_iso(now) if now is not None else None)
    _narrow_interviewers(document, result, clear_grants=False)
    return result


def revoke_unfinished(document, *, now, reason=RESTORE, revoke_credentials=False):
    """End unfinished links and unsafe fenced credentials in an offline web-state document."""
    validate_maintenance(document)
    when = now_iso(now)
    result = {'links': [], 'credentials': [], 'agents': [], 'grants': [], 'quarantined': []}
    records = _quarantine_unreadable_links(document, result, when=when)
    assigned = {row['interviewer_credential_id'] for row in records.values() if row['state'] != 'finished'}
    for credential, row in document.get('fenced_credentials', {}).items():
        scopes = row.get('scopes')
        interview = isinstance(scopes, list) and 'interview' in scopes
        if (revoke_credentials or credential in assigned or interview) and row.get('revoked') is not True:
            row['revoked'] = True
            result['credentials'].append(credential)
    if reason == ROLLBACK:
        _narrow_interviewers(document, result, clear_grants=True)
    audited = set()
    session_fields = ('bound_session_hash', 'bound_csrf', 'bind_nonce_hash', 'bind_nonce_until')
    for record in records.values():
        if record['state'] == 'finished':
            continue
        has_session = any(record[field] is not None for field in session_fields)
        if record['state'] in ('revoked', 'expired') and not has_session:
            continue
        if record['state'] == 'pending' and now - record['issued_raw'] >= record['ttl'] and not has_session:
            continue
        _end_record(record, reason, when)
        result['links'].append(record['id'])
        key = (record['project'], record['interview_id'])
        if key in audited:
            continue
        audited.add(key)
        document.setdefault('audit', []).append({
            'time': when, 'action': 'interviews.revoked', 'outcome': 'committed', 'project_id': record['project'],
            'request_id': None, 'user_id': None, 'actor': None, 'credential_id': None,
            'reason': 'interview=%s link=%s %s' % (record['interview_id'], record['id'], reason)})
    if audited:
        del document['audit'][:-AUDIT_LIMIT]
    return result


def _may_end(service, principal, project_id, record):
    """(Lock held, authority refreshed.) Revoke and "Not them": the inviter, or one who holds
    ``interviews.invite`` here. Anyone else gets a uniform 404 (matching ``invites.revoke``)."""
    if record['inviter'] != principal.user_id and not _holds_invite(service, principal, project_id):
        raise not_found('Interview link not found')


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


def list_for(service, principal, project_id, folder, *, enabled, secure=None):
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
    not_ready_sentence = None
    bind_ready = False
    if enabled is True:
        if expected_public_origin(service) is None:
            not_ready_sentence = NO_PUBLIC_ORIGIN
        elif secure is False:
            not_ready_sentence = HTTPS_REQUIRED
        else:
            bind_ready = True
    return {
        'enabled': enabled is True, 'off_sentence': None if enabled is True else INTERVIEW_LINKS_OFF,
        'bind_ready': bind_ready, 'not_ready_sentence': not_ready_sentence,
        'items': items, 'damaged': damaged if may_invite else [], 'may_invite': may_invite,
        'check_code_default': CHECK_CODE_DEFAULT,
        'default_ttl_hours': DEFAULT_TTL_HOURS, 'min_ttl_hours': MIN_TTL_HOURS,
        'max_ttl_hours': MAX_TTL_HOURS,
        'pending': {'mine': mine, 'mine_limit': PENDING_MAX_PER_INVITER,
                    'all': total, 'all_limit': PENDING_MAX_TOTAL},
        'generated_at': now_iso(service._now()),
    }


def _restarted_interviews(folder):
    """Interview ids in ``folder`` that have already been superseded by a 'Start again' interview."""
    restarted = set()
    try:
        ids = interview_store.list_ids(folder)
    except interview_store.Refusal:
        return restarted
    for interview_id in ids:
        try:
            meta = interview_store.read_interview(folder, interview_id)
        except interview_store.Refusal:
            continue
        origin = meta.get('reissued_from')
        if isinstance(origin, str):
            restarted.add(origin)
    return restarted


def _notices(service, record, enabled, interview=None, lines=(), *, restarted=False):
    """Notices carry identifiers and a display sentence, for the inviter only. A recovery fault (C6)
    comes first, beside the link's other notices, for as long as it stands; its audit line is once."""
    output = _link_notices(service, record, enabled, interview, lines, restarted=restarted)
    fault = recovery_fault(record)
    if fault is not None:
        output.insert(0, dict(fault, kind='recovery_fault', project=record['project'],
                              interview_id=record['interview_id']))
    return output


def recovery_fault(record):
    """A finished link's standing recovery fault (C6) as every reader of the interview reads it
    (``read``'s ``recovery_fault``; r2, agy F4), or None. The inviter is also told in the notices."""
    if record['state'] != 'finished' or record['recovery_fault_at'] is None:
        return None
    return {'link_id': record['id'], 'since': record['recovery_fault_at'],
            'message': '%s’s confirmed items could not be prepared: the summary they confirmed is not '
                       'the one in the interview. Ask an operator to look at it.' % record['label']}


def _link_notices(service, record, enabled, interview=None, lines=(), *, restarted=False):
    label = record['label']
    link = record['id']

    def notice(kind, message, **fields):
        return dict(fields, kind=kind, message=message, link_id=link,
                    project=record['project'], interview_id=record['interview_id'])

    cause = record['revoked_by']
    state = status(service, record)
    if state != 'finished' and interview is not None and interview['state'] == 'closed':
        if restarted:
            return []
        return [notice('not_them', '%s’s interview was closed because the link was used by someone else. '
                       'Start again for %s?' % (label, label))]
    if cause == RESTORE:
        return [notice('restore', '%s’s link was ended by a restore of the web state on %s; re-issue it '
                       'if the interview should go on.' % (label, record['revoked_at']))]
    if cause == ROLLBACK:
        return [notice('rollback', '%s’s link was ended after a rollback on %s; re-issue it if the '
                       'interview should go on.' % (label, record['revoked_at']))]
    if cause == CHECK_CODE:
        return [notice('check_code', '%s’s link was closed after 5 wrong codes.' % label)]
    if cause in (RECHECK_ARCHIVED, RECHECK_UNUSABLE, RECHECK_INVITER):
        detail = {RECHECK_ARCHIVED: 'the project was archived',
                  RECHECK_UNUSABLE: 'the project can no longer run interviews',
                  RECHECK_INVITER: 'you no longer hold the right to run interviews in %s' % record['project']}
        return [notice('recheck', '%s’s interview ended: %s.' % (label, detail[cause]))]
    if state == 'expired':
        return [notice('expired', '%s’s link expired unused.' % label)]
    if state == 'revoked' or (state == 'finished' and record['binding_confirmed_at'] is not None):
        return []
    if state == 'bound' and _bound_session_expired_absolute(service, record):
        return []
    if enabled is not True:
        return [notice('suspended', INTERVIEW_LINKS_OFF)]
    if state not in ('bound', 'finished'):
        return []
    output = []
    if record['binding_confirmed_at'] is None:
        browser = (record['bound_from'] or {}).get('browser_family', 'unknown browser')
        binding = '%s’s link was used at %s (%s). Was that them?' % (label, record['bound_at'], browser)
        output.append(notice('bound', binding, needs_confirmation=True))
    recent = _traffic_window(service, ('refused-bind', link), service._now(), AUDIT_WINDOW)
    if recent:
        first = now_iso(recent[0])
        output.append(notice('refused_bind', 'Someone tried to use %s’s link again (%d times since %s). '
                             'If %s did not ask for a new one, revoke and re-issue.' %
                             (label, len(recent), first, label), count=len(recent), since=first))
    if lines and _paused(lines) and interview is not None:
        paused_at = datetime.fromisoformat(lines[-1]['created_at'].replace('Z', '+00:00')).timestamp()
        if service._now() - paused_at >= 24 * AUDIT_WINDOW:
            _guest_audit(service, record, 'paused_day', None)
            output.append(notice('paused', '%s has not answered for a day.' % label))
    return output


def notices_for(service, principal, folder_of, *, enabled, limit):
    """The inviter's notices on My work, from projects they can still read.

    Only the newest link of each interview produces notices, so acting on a notice (re-issue,
    start-again, confirm-binding) clears it, and ended/superseded records avoid disk reads.
    """
    if principal.via != 'session':
        return []
    with service.store.lock:
        service._refresh_authority(principal)
        moment = service._expiry_now()
        result = []
        seen_interviews = set()
        restarted_by_project = {}
        special_causes = (RESTORE, ROLLBACK, CHECK_CODE, RECHECK_ARCHIVED, RECHECK_UNUSABLE, RECHECK_INVITER)
        for record in reversed(list(links(service).values())):
            iv_key = (record['project'], record['interview_id'])
            if iv_key in seen_interviews:
                continue
            seen_interviews.add(iv_key)
            if record['inviter'] != principal.user_id:
                continue
            state = status(service, record, moment)
            cause = record['revoked_by']
            # Fast-skip links that cannot yield a notice before touching disk.
            if state == 'pending' and enabled is True:
                continue
            if state == 'finished' and record['binding_confirmed_at'] is not None:
                continue
            if state == 'bound' and _bound_session_expired_absolute(service, record, moment):
                continue
            if state == 'revoked' and cause not in special_causes and record['bound_at'] is None:
                continue
            try:
                service._check_authority_locked(principal, record['project'], CAP_READ)
            except HttpError:
                continue
            interview, lines, restarted = None, (), False
            needs_disk = (state == 'bound'
                          or (state == 'revoked' and record['bound_at'] is not None))
            if needs_disk:
                try:
                    folder = folder_of(record['project'])
                    interview = _meta(folder, record['interview_id'])
                    if state == 'bound':
                        lines = _lines(folder, record)
                    if interview['state'] == 'closed':
                        restarted_set = restarted_by_project.get(record['project'])
                        if restarted_set is None:
                            restarted_set = restarted_by_project[record['project']] = _restarted_interviews(folder)
                        restarted = record['interview_id'] in restarted_set
                except HttpError:
                    pass
            result.extend(_notices(service, record, enabled, interview, lines, restarted=restarted))
            if len(result) >= limit:
                break
        return result[:limit]


#: Shown beside the brief editor and with every read of an interview (design 2.2).
BRIEF_EDITOR_WARNING = ('The person you invite may see this. The assistant uses it to ask questions '
                        'and can be asked about it.')
#: What a member reads of a guest's words or of the assistant's drafts is marked as not reviewed
#: (design 2.5, I4): it is evidence, not a decision. (``correction`` joins it in step 3c.)
UNREVIEWED_KINDS = ('answer', 'correction', 'note', 'summary')


def member_line(line):
    """One stored line as a member reads it: an accept intent's nonce never leaves the file (as a
    room's does not, rooms round 6), and a guest's words and the drafts are marked unreviewed."""
    view = {field: value for field, value in line.items() if field != 'nonce'}
    if line['kind'] in UNREVIEWED_KINDS:
        view['trust'] = 'unreviewed'
    return view


def batch_lines(shown, lines):
    """``shown`` (some of ``lines``) without an item line while ``lines`` have no completion marker:
    no partial batch shows anywhere before the marker (design 2.5 step 6; r3, Codex R2-06)."""
    if interview_store.completion_marker(lines) is not None:
        return list(shown)
    return [line for line in shown if line['kind'] != 'item']


def _last_sequence_shown(interview, lines):
    """The read's ``last_sequence``, gated as ``batch_lines`` gates the lines: while item lines wait
    for their completion marker, the last line a read can show, so the page offers no "More
    messages" for lines it will never show (kittrial-5bb.673 r4, n3)."""
    if interview_store.completion_marker(lines) is not None:
        return interview['last_sequence']
    return max((line['sequence'] for line in lines if line['kind'] != 'item'), default=0)


def items_view(interview, lines, matching=()):
    """The items part of a member's read (design 2.5 step 6): ``items`` is None until the completion
    marker, ``preparing`` says a guest has confirmed and the items are not all written yet, and
    ``confirmed_summary`` is the summary the items came from."""
    marker = interview_store.completion_marker(lines)
    summary = None
    if marker is not None:
        summary = next((line for line in lines if line['kind'] == 'summary'
                        and line['sequence'] == marker['summary_sequence']), None)
    finished = any(record['state'] == 'finished' for record in matching)
    return {'preparing': marker is None and finished,
            'preparing_message': interview_store.PREPARING_MESSAGE if marker is None and finished else None,
            'confirmed_summary': None if summary is None else {
                'sequence': summary['sequence'], 'revision': summary['revision'], 'text': summary['text'],
                'created_at': summary['created_at'], 'trust': 'unreviewed'},
            'notice': interview_store.ACCEPT_NOTICE if marker is not None else None,
            'items': interview_store.items_from_lines(lines)}


def reader_lines(service, principal, project_id, folder, interview_id):
    """The one reader gate of an interview's member reads (the read, its items and its export):
    ``(records, matching, interview, lines)`` under ``store.lock``. Only a reader
    (:func:`can_read_interview`); anyone else who may read the project gets 403 ``NOT_A_READER``."""
    _person(service, principal)
    _check_interview(interview_id)
    with service.store.lock:
        service._refresh_authority(principal)
        service._check_authority_locked(principal, project_id, CAP_READ)
        records = links(service)
        matching = _of_interview(records, project_id, interview_id)
        known_reader = (_holds_invite(service, principal, project_id)
                        or any(principal.user_id in (rec['inviter'], rec.get('consenting_owner'))
                               for rec in matching))
        try:
            interview = _meta(folder, interview_id)
        except HttpError as error:
            if error.status == 500 and not known_reader:
                raise forbidden(NOT_A_READER) from None
            raise
        if not can_read_interview(service, principal, project_id, interview, links_of_it=matching):
            raise forbidden(NOT_A_READER)
        try:
            lines = interview_store.load_lines(folder, interview_id)
        except interview_store.Refusal as error:
            raise _refused(error) from None
        return records, matching, interview, lines


def read(service, principal, project_id, folder, interview_id, since, limit, *, enabled=True):
    """One interview: its record, the lines from ``since`` on (at most ``limit``, as ``member_line``),
    the open question and the last sequence; the progress line, the brief warning and the items part
    (``items_view``). Only a reader (``reader_lines``). A finished link whose items are not all written
    is completed first, after the reader check and outside the read's section (C6, ``complete_items``)."""
    with service.store.lock:
        found = reader_lines(service, principal, project_id, folder, interview_id)
        if not any(rec['state'] == 'finished' and rec['items_complete_at'] is None for rec in found[1]):
            return _read_answer(service, principal, project_id, folder, interview_id, since, limit, enabled, found)
    complete_items(service, folder, project_id, interview_id, enabled=enabled)
    with service.store.lock:
        found = reader_lines(service, principal, project_id, folder, interview_id)
        return _read_answer(service, principal, project_id, folder, interview_id, since, limit, enabled, found)


def _read_answer(service, principal, project_id, folder, interview_id, since, limit, enabled, found):
    """(store.lock held.) ``read``'s answer from what ``reader_lines`` found."""
    records, matching, interview, lines = found
    moment = service._expiry_now()
    restarted = (interview['state'] == 'closed'
                 and interview_id in _restarted_interviews(folder))
    answer = {
        'interview': interview_view(service, interview, records, moment),
        'lines': [member_line(line) for line in batch_lines(lines[since:since + limit], lines)],
        'open_question': interview_store.open_question(lines),
        'last_sequence': _last_sequence_shown(interview, lines),
        'enabled': enabled is True,
        'may_invite': _holds_invite(service, principal, project_id),
        'notices': _notices(service, matching[0], enabled, interview, lines, restarted=restarted)
        if matching and matching[0]['inviter'] == principal.user_id else [],
        'recovery_fault': next((fault for fault in map(recovery_fault, matching) if fault is not None), None),
        'progress': interview_store.progress(interview, lines),
        'brief_warning': BRIEF_EDITOR_WARNING,
    }
    answer.update(items_view(interview, lines, [dict(rec, state=status(service, rec, moment))
                                                for rec in matching]))
    return answer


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
        _prune_links(service)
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

    ``link_id`` names the link to replace: it must belong to this interview, and may be pending, bound,
    expired or revoked already. While ANY link of the interview is finished, 409 ``FINISHED_LINK``
    whatever ``link_id`` names or when it is absent (as the posts route refuses): a confirmed interview
    whose items are not all written yet is still open, and a new link would clear its binding
    confirmation and show a new guest the confirmed summary (kittrial-5bb.673 r2, agy F1). When another
    link of the interview is live, or when ``link_id`` is absent and the interview has a live link,
    409: a link is replaced, never added beside a live one. The re-issuer becomes the inviter of the new link; its check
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
        records = links(service)
        siblings = _of_interview(records, project_id, interview_id)
        # A finished link answers first: a normal confirm closes the folder too, and its inviter is
        # told the interview is finished, not that someone else used its link (r3, Codex R2-01).
        if any(status(service, other) == 'finished' for other in siblings):
            raise conflict(FINISHED_LINK)
        if interview['state'] != 'open':
            raise conflict(CLOSED % interview['label'])
        old = None
        if payload.get('link_id') is not None:
            old = _find_link(service, project_id, interview_id, payload['link_id'])[1]
        for other in siblings:
            if other is not old and status(service, other) in ('pending', 'bound'):
                raise conflict(HAS_A_LINK)
        label = check_label(interview['label'], service.state)
        _check_pending_caps(service, principal.user_id, replacing=old)
        if old is not None and status(service, old) in ('pending', 'bound'):
            _ended(service, old, principal)
            service._save_narrowing()
        try:
            prior_interview, interview = interview_store.clear_binding_confirmation(folder, interview_id)
        except interview_store.Refusal as error:
            raise _refused(error) from None
        try:
            record, token, code = _file_link(service, principal, project_id, label, interview_id,
                                             ttl_hours=ttl_hours, with_code=True,
                                             link_from=old['id'] if old is not None else None)
        except BaseException:
            if prior_interview is not None:
                try:
                    interview_store.write_interview(folder, prior_interview)
                except Exception:
                    pass
            raise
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
    the guest. The inviter can confirm while the link is bound, or after the guest finishes when
    the binding has yet to be confirmed. A second confirmation while bound is idempotent. The
    interview's folder is written first, with its prior state restored if the link save fails.
    """
    _person(service, principal)
    require_enabled(enabled() if callable(enabled) else enabled)
    _check_interview(interview_id)

    def binding():
        project, _role = service._check_authority_locked(principal, project_id, CAP_INTERVIEWS_INVITE)
        _check_open_project(project)
        digest, record = _find_link(service, project_id, interview_id, link_id)
        if record['inviter'] != principal.user_id:
            raise forbidden(NOT_YOURS_TO_CONFIRM)
        state_now = status(service, record)
        if state_now == 'pending':
            raise conflict(NOT_BOUND)
        if state_now not in ('bound', 'finished') or (state_now == 'finished' and record['binding_confirmed_at'] is not None):
            raise conflict(ENDED % state_now)
        return digest, record

    with service.store.lock:
        _digest, record = binding()
        if record['binding_confirmed_at'] is not None:
            return {'link': link_view(service, record)}
        _meta(folder, interview_id)
    with interview_lock(folder, interview_id), service.store.lock:
        if callable(enabled):
            require_enabled(enabled())
        digest, record = binding()
        if record['binding_confirmed_at'] is None:
            confirmed_at = now_iso(service._now())
            try:
                prior, _updated = interview_store.confirm_binding(folder, interview_id, principal.user_id,
                                                                  confirmed_at, replace=True)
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


# -- the guest: view, bind and the guest route family (slice 1, step 3) --------------------------------
#
# Anonymous to the dispatcher (``anonymous=True, csrf=False``), as the invites' routes are: nobody is
# authenticated, so the built CSRF comparison never runs. ``guest_request`` below is the guest route
# family's ONE entry point and does what those two would have, for a guest: it reads ONLY the link's
# own cookie (the handler's ``_guest_cookie``), refuses an ``Authorization`` header, ignores
# ``orchestra_session``, takes the interview's one authority decision (``interview_decision``), finds
# the session unexpired and checks the link's own CSRF value on every write (``guest_csrf_ok``). No
# route but the guest routes reads an ``orchestra_guest_*`` cookie, and these read no other one
# (the isolation rule of the design, M4).
#
# Nothing a guest does makes a session, an account or a credential: a guest token is kept as
# ``bound_session_hash`` in its link record alone, and ``Service.authenticate`` is not changed.
#
# What writes (design 1.5), so W1 and G19 can be counted exactly: a view, a guest read and every
# refusal that changes nothing write nothing (the routes mark their refusals ``_audited_refusal``, so
# the default denial audit does not write either). A bind is one widening. The fifth wrong code, a
# revocation by the decision and ``forget`` are narrowings. The first guest request a bound session's
# token authenticates clears the bind nonce: one narrowing, and none after it. A guest's lines and
# the idle stamp go to the interview's folder, never to the state.

#: How long a page's bind nonce may retry its bind, in seconds (1.3 step 4).
BIND_NONCE_TTL = 120
#: Wrong check codes that end a link (1.9, G13).
CHECK_CODE_MAX_MISSES = 5
#: A guest session's life, in seconds: idle, refreshed only by an answer, a skip or a pause that
#: really pauses (1.4, G15), and absolute, from the bind. The installation's settings are held to
#: the bounds beside them (``session_lives``).
SESSION_IDLE = 24 * 3600
SESSION_IDLE_MIN = 3600
SESSION_IDLE_MAX = 72 * 3600
SESSION_ABSOLUTE = 7 * 24 * 3600
SESSION_ABSOLUTE_MIN = 24 * 3600
SESSION_ABSOLUTE_MAX = 14 * 24 * 3600
#: The idle stamp is kept in memory and saved to the interview's folder at most this often (1.4).
STAMP_SAVE_EVERY = 300
#: The forms of what the guest routes take: a link token (as ``http_auth.new_token`` makes one), the
#: nonce a page makes once (16 random bytes or more, URL-safe), a check code, and the link's cookie.
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z')
NONCE = re.compile(r'[A-Za-z0-9_-]{22,128}\Z')
CODE = re.compile(r'[0-9]{6}\Z')
GUEST_COOKIE_PREFIX = 'orchestra_guest_'
#: What the view and the bind take in their body; a skip and a pause take an empty ``text`` or none.
VIEW_FIELDS = ('token',)
BIND_BODY = ('token', 'nonce', 'code')
ANSWER_FIELDS = ('text', 'operation_id')
SKIP_FIELDS = ('operation_id', 'text')
#: What each guest route takes in its body: a read takes nothing, and a forget its operation id (its pause).
CONFIRM_FIELDS = ('summary_sequence', 'operation_id')
#: What each guest route takes in its body: a read takes nothing, and a forget its operation id (its pause).
#: Step 3c: a confirm names the summary the guest read, and a correction ("Fix something") is a text.
GUEST_FIELDS = {'me': (), 'answer': ANSWER_FIELDS, 'skip': SKIP_FIELDS, 'pause': SKIP_FIELDS,
              'forget': ('operation_id',), 'confirm': CONFIRM_FIELDS, 'correct': ANSWER_FIELDS}
#: The guest route family's actions; a write (every one but ``me``) is behind ``guest_csrf_ok``.
GUEST_ACTIONS = ('me', 'answer', 'skip', 'pause', 'forget', 'confirm', 'correct')
#: The line a guest action writes, where it is not the action's own name.
GUEST_LINE_KIND = {'correct': 'correction'}
NO_SUMMARY = 'There is no summary to confirm yet.'
NO_CORRECTION = 'There is no summary to correct yet.'

HTTPS_REQUIRED = ('An interview link needs HTTPS: this request came over plain HTTP, so it is refused and '
                  'the link is untouched.')
ORIGIN_REFUSED = 'This request does not come from the site the interview link was opened on, so it is refused.'
NO_PUBLIC_ORIGIN = ('Interview links are not ready on this installation: the operator starts the service with '
                    'its public origin (--public-origin) first.')
LINK_UNKNOWN = 'This link is not one this site made, or it is not written right.'
LINK_ENDED = 'This link is %s. Ask %s for a new one.'
LINK_USED = 'This link has already been used. Ask %s for a new one.'
THE_SENDER = 'the person who sent it to you'
TOO_MANY_OPEN = ('Too many interviews are open in this project already (at most %d). Ask %s to go on later.')
CODE_WRONG = 'That is not the check code. %d tries left.'
CODE_GONE = 'This link was closed after %d wrong check codes. Ask %s for a new one.'
CODE_NOT_NEEDED = 'This link needs no check code.'
BEARER_REFUSED = 'An interview page takes no Authorization header.'
SESSION_REFUSED = 'This browser holds no session of that interview. Open the link again.'
SESSION_ENDED = 'This interview\'s session ended after a time with no answer. Ask %s for a new link.'
CSRF_REFUSED = 'The page\'s security value does not match this interview session. Reload the page.'
INTERVIEW_CLOSED = 'This interview is closed.'
PAUSED = 'Interviews are switched off on this installation: this one waits until they are on again.'
SESSION_LIFE_REFUSAL = ('The guest interview session\'s life must be an idle limit from 1 to 72 hours and an '
                        'absolute limit from 1 to 14 days, the absolute one never shorter than the idle one.')

MISS_COUNT = 30
MISS_WINDOW = 15 * 60
MISS_INTERVAL = 10
VIEW_INTERVAL = 3
VIEW_SOURCE_LIMIT = 60
GUEST_READ_INTERVAL = 3
GUEST_WRITE_INTERVAL = 2
GUEST_WRITE_LIMIT = 300
FORGET_INTERVAL = 60
AUDIT_WINDOW = 3600
TRAFFIC_KEYS = 4096


def traffic_limits(overrides=None):
    """The S1 traffic budget defaults and the installation's optional overrides."""
    defaults = {
        'misses': MISS_COUNT, 'miss_window_seconds': MISS_WINDOW, 'miss_interval_seconds': MISS_INTERVAL,
        'view_interval_seconds': VIEW_INTERVAL, 'views_per_hour': VIEW_SOURCE_LIMIT,
        'read_interval_seconds': GUEST_READ_INTERVAL, 'write_interval_seconds': GUEST_WRITE_INTERVAL,
        'writes_per_interview': GUEST_WRITE_LIMIT, 'forget_interval_seconds': FORGET_INTERVAL,
    }
    if overrides is None:
        return defaults
    if not isinstance(overrides, dict) or overrides.keys() - defaults.keys():
        raise ValueError('interview_rate_limits must be an object with known limit names.')
    for key, value in overrides.items():
        if type(value) is not int or not 1 <= value <= 3600:
            raise ValueError('Each interview_rate_limits value must be a whole number from 1 to 3600.')
        defaults[key] = value
    return defaults


def _traffic_window(service, key, now, seconds):
    """Recent timestamps for one budget. Called with the store lock held."""
    buckets = service.__dict__.setdefault('_interview_traffic', {})
    entries = buckets.setdefault(key[0], {})
    identity = key[1:]
    recent = entries.pop(identity, [])
    if len(entries) >= TRAFFIC_KEYS:
        del entries[next(iter(entries))]
    recent[:] = [stamp for stamp in recent if 0 <= now - stamp < seconds]
    entries[identity] = recent
    return recent


def _paced(seconds):
    error = HttpError(429, 'interview_rate_limited', 'Please wait before trying this interview request again.')
    error.retry_after = max(1, math.ceil(seconds))
    return error


def _take_slots(service, *limits):
    """Reserve all the request's slots together under the store lock."""
    now = service._now()
    slots = []
    for key, seconds, count in limits:
        recent = _traffic_window(service, key, now, seconds)
        if len(recent) >= count:
            raise _paced(seconds - (now - recent[0]))
        slots.append(recent)
    for recent in slots:
        recent.append(now)


def _guest_attempt(service, source, limits):
    """A separate, soft source budget shared by the anonymous view and bind."""
    group = address_group(source) if source else 'unknown'
    now = service._now()
    misses = _traffic_window(service, ('miss', group), now, limits['miss_window_seconds'])
    if len(misses) >= limits['misses']:
        interval = limits['miss_interval_seconds']
        last = _traffic_window(service, ('miss-pace', group), now, interval)
        waiting = max(misses[-1], last[-1] if last else misses[-1]) + interval - now
        if waiting > 0:
            raise _paced(waiting)
        last.append(now)
    return group, misses


def _guest_miss(service, misses, limits):
    misses.append(service._now())
    del misses[:-limits['misses']]


def _guest_audit(service, record, kind, request_id, *, persist=False):
    """Coalesce a guest event per interview. Never put request data in the audit."""
    now = service._now()
    window = math.inf if kind in ('viewed', 'paused_day') else AUDIT_WINDOW
    events = service.__dict__.setdefault('_interview_guest_audit', {})
    key = (record['project'], record['interview_id'], kind)
    existing = events.pop(key, None)
    if existing is not None and 0 <= now - existing[0] < window:
        existing[1]['repeats_omitted'] += 1
        events[key] = existing
        return
    if len(events) >= TRAFFIC_KEYS:
        del events[next(iter(events))]
    reason = 'interview=%s link=%s' % (record['interview_id'], record['id'])
    event = service.audit(request_id, None, 'interviews.' + kind, 'committed',
                          project_id=record['project'], reason=reason)
    event['repeats_omitted'] = 0
    events[key] = (now, event)
    if persist:
        try:
            service._save_narrowing()
        except Exception:
            event['outcome'] = 'committed-unsaved'


def _remember_refused_bind(service, record):
    now = service._now()
    recent = _traffic_window(service, ('refused-bind', record['id']), now, AUDIT_WINDOW)
    # Retain the oldest and newest times while counting a bounded number of attempts.
    if len(recent) < 3600:
        recent.append(now)
    else:
        recent[-1] = now


def _audit_bound(service, record, request_id):
    """Record the first bind of an interview per hour, called only after the bind's save commits."""
    prefix = 'interview=%s ' % record['interview_id']
    now = service._now()
    for event in reversed(service.state['audit']):
        if (not isinstance(event, dict) or event.get('action') != 'interviews.bound'
                or event.get('project_id') != record['project'] or not _iso(event.get('time'))):
            continue
        reason = event.get('reason')
        if not isinstance(reason, str) or not reason.startswith(prefix):
            continue
        when = datetime.fromisoformat(event['time'].replace('Z', '+00:00')).timestamp()
        if 0 <= now - when < AUDIT_WINDOW:
            repeats = event.get('repeats_omitted')
            event['repeats_omitted'] = repeats + 1 if type(repeats) is int else 1
            return
    service.audit(request_id, None, 'interviews.bound', 'committed', project_id=record['project'],
                  reason='%slink=%s from=%s/%s' % (prefix, record['id'], record['bound_from']['address_group'],
                                                    record['bound_from']['browser_family']))


def session_lives(idle=None, absolute=None):
    """The guest session's idle and absolute limits, in seconds: the reviewed defaults when ``None``,
    each within its bounds, and the absolute one never shorter than the idle one. Anything else is
    refused with one sentence, where the setting is read and before any state is opened."""
    idle = SESSION_IDLE if idle is None else idle
    absolute = SESSION_ABSOLUTE if absolute is None else absolute
    for value, low, high in ((idle, SESSION_IDLE_MIN, SESSION_IDLE_MAX),
                             (absolute, SESSION_ABSOLUTE_MIN, SESSION_ABSOLUTE_MAX)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(SESSION_LIFE_REFUSAL)
    if absolute < idle:
        raise ValueError(SESSION_LIFE_REFUSAL)
    return idle, absolute


def expected_public_origin(service):
    """The origin a browser sends for this site (``https://host[:port]``): the installation's configured
    public origin (``Service.public_origin``) in the one compared form, or None when it has none or it
    is not an https origin, and then no link binds. A bind compares the request's Origin with THIS,
    never with its Host (1.3 step 3)."""
    return origin_form(getattr(service, 'public_origin', None))


def check_transport(secure, origin, fetch_site, expected):
    """G3 and N2 at the edge, before anything of a link is read. ``secure`` is ``_is_secure()``;
    ``origin`` is the Origin header (None when absent) and ``fetch_site`` Sec-Fetch-Site; ``expected``
    is ``expected_public_origin``. TLS first. Then the origin the request claims: an Origin header must
    be the configured one (``Origin: null`` never is), and an absent one needs ``Sec-Fetch-Site:
    same-origin``."""
    if secure is not True:
        raise HttpError(403, 'https_required', HTTPS_REQUIRED)
    if expected is None:
        raise HttpError(503, 'interview_links_unavailable', NO_PUBLIC_ORIGIN)
    if origin is not None:
        if origin_form(origin) != expected:
            raise HttpError(403, 'origin_refused', ORIGIN_REFUSED)
        return
    if fetch_site != 'same-origin':
        raise HttpError(403, 'origin_refused', ORIGIN_REFUSED)


def guest_path(link_id):
    return '/v1/interview/%s/' % link_id


def guest_cookie(link_id, token=None):
    """The ``Set-Cookie`` value of the interview page's own cookie for ``link_id``: the guest token on a
    bind, or the cookie's end (``Max-Age=0``) on a forget (1.3 step 3, 1.5). HttpOnly, SameSite=Strict
    and Secure, and named for the link, so two interviews fit in one browser. The path is tidiness, not
    isolation: the server rule is (``_guest_cookie`` reads only this one)."""
    attributes = '%s=%s; Path=%s; HttpOnly; SameSite=Strict; Secure' % (
        GUEST_COOKIE_PREFIX + link_id, token if token is not None else '', guest_path(link_id))
    return attributes if token is not None else attributes.replace('; HttpOnly', '; Max-Age=0; HttpOnly')


_FAMILIES = ((re.compile(r'Firefox/'), 'Firefox'), (re.compile(r'Edg/'), 'Edge'), (re.compile(r'OPR/'), 'Opera'),
             (re.compile(r'Chrome/'), 'Chrome'), (re.compile(r'Safari/'), 'Safari'), (re.compile(r'curl/'), 'curl'),
             (re.compile(r'[Ww]get'), 'wget'), (re.compile(r'Python-urllib|python-requests'), 'python'))


def browser_family(user_agent):
    """A coarse family of the User-Agent (what ``bound_from`` keeps, never the whole string)."""
    text = user_agent if isinstance(user_agent, str) else ''
    for pattern, family in _FAMILIES:
        if pattern.search(text):
            return family
    return 'other' if text else 'none'


def _guest_off():
    error = HttpError(403, 'interview_links_disabled', PAUSED)
    error.nothing_done = True
    return error


def _narrowing(service, request_id=None, action=None, *, project_id=None, reason=None):
    """Save a narrowing on the guest's path, with its audit line when ``action`` names one: the line
    says ``committed`` when the save wrote, and ``committed-unsaved`` when it failed (the narrowing
    then holds in memory and the state is marked unsaved, so the next save writes both: a kept
    narrowing, as ``Service._save_narrowing`` keeps one). The nonce's clear has no line. A failed
    save is not the guest's to be told: the answer stays the one the narrowing earns."""
    event = None
    if action is not None:
        event = service.audit(request_id, None, action, 'committed', project_id=project_id, reason=reason)
    try:
        service._save_narrowing()
    except Exception:
        if event is not None:
            event['outcome'] = 'committed-unsaved'


def _ask(service, record):
    """Whom the holder of ``record`` is told to ask: the inviter's name when the link needs no check code
    (the view gives it then too), else nobody's. A holder without the code learns nothing (1.9)."""
    if record['check_code_hash'] is not None:
        return THE_SENDER
    return str(_name_of(service, record['inviter']))[:ID_MAX]


def _by_token(service, token):
    """(Lock held.) The record a token names and its key in the state: the one answer (404) for a token
    that is unknown, is not a token's shape, or whose record is damaged. A miss, which step 4 counts."""
    if not _matches(token, TOKEN):
        raise HttpError(404, 'link_not_found', LINK_UNKNOWN)
    digest = token_hash(token)
    record = links(service).get(digest)
    if record is None:
        raise HttpError(404, 'link_not_found', LINK_UNKNOWN)
    return digest, record


def _by_id(service, link_id):
    """(Lock held.) The link ``link_id`` names, in any project (a guest route's path names none): 404
    when none does. The id is unique across the state (``new_record`` makes it so)."""
    for record in links(service).values():
        if record['id'] == link_id:
            return record
    raise HttpError(404, 'link_not_found', LINK_UNKNOWN)


def public_view(service, token, *, enabled, secure, folder_of, source=None, request_id=None, limits=None,
                unusable=None):
    """What the signed-out interview page shows for a token (1.3 step 2). Nothing is written (G2).

    The link id, its state and whether a check code is needed; the inviter's name, the label and the
    intro only when no code is needed, so a holder without the code learns neither the project nor
    the topic (1.9). For a bound link the link id and ``bound``, and nothing else: the page then reads
    ``GET me`` with the cookie it holds. An ended link is a 410 that says which end. TLS and the
    installation switch are checked before anything of a link is revealed (design 1.1, G7).
    """
    if secure is not True:
        raise HttpError(403, 'https_required', HTTPS_REQUIRED)
    if enabled is not True:
        raise _guest_off()
    limits = traffic_limits(limits)
    with service.store.lock:
        group, misses = _guest_attempt(service, source, limits)
        try:
            _digest, record = _by_token(service, token)
        except HttpError:
            _guest_miss(service, misses, limits)
            raise
        state_now = status(service, record)
        if state_now == 'bound':
            _take_slots(service, (('view-link', record['id']), limits['view_interval_seconds'], 1),
                        (('view-source', group), AUDIT_WINDOW, limits['views_per_hour']))
            return {'link': record['id'], 'state': 'bound'}
        if state_now != 'pending':
            _guest_miss(service, misses, limits)
            if state_now == 'expired':
                _guest_audit(service, record, 'expired', request_id)
            raise HttpError(410, 'link_ended', LINK_ENDED % (state_now, _ask(service, record)))
        project = (service.state.get('projects') or {}).get(record['project'])
        if (not isinstance(project, dict) or project.get('archived')
                or (unusable is not None and unusable(record['project']) is not None)
                or not _inviter_holds(service, record)):
            _guest_miss(service, misses, limits)
            raise HttpError(410, 'link_ended', LINK_ENDED % ('revoked', THE_SENDER))
        _take_slots(service, (('view-link', record['id']), limits['view_interval_seconds'], 1),
                    (('view-source', group), AUDIT_WINDOW, limits['views_per_hour']))
        shown = {'link': record['id'], 'state': 'pending',
                 'check_code_needed': record['check_code_hash'] is not None}
        if not shown['check_code_needed']:
            interview = _meta(folder_of(record['project']), record['interview_id'])
            if interview['state'] != 'open':
                raise HttpError(410, 'link_ended', LINK_ENDED % ('closed', THE_SENDER))
            shown.update(label=record['label'], inviter=str(_name_of(service, record['inviter']))[:ID_MAX],
                         intro=interview['intro'])
        _guest_audit(service, record, 'viewed', request_id)
        return shown


def _inviter_holds(service, record):
    """(Lock held.) Whether the link's inviter still holds ``interviews.invite`` in the link's project and
    is not disabled, read from the state alone (there is no session on the guest's path): as
    ``invites._holds`` reads it."""
    user = (service.state.get('users') or {}).get(record['inviter'])
    if not isinstance(user, dict) or user.get('disabled'):
        return False
    if user.get('superuser'):
        return True
    members = (service.state.get('memberships') or {}).get(record['project'])
    role = members.get(record['inviter']) if isinstance(members, dict) else None
    return CAP_INTERVIEWS_INVITE in ROLE_CAPABILITIES.get(role, frozenset())


def interview_decision(service, project_id, record, *, enabled, unusable=None, request_id=None):
    """The interview's one authority decision for the link ``record`` (design 2.6): steps 1 to 3 in
    slice 1; steps 4 and 5, the consenting owner and the interviewer, come with the interviewer.

    Answers ``'open'``; ``'suspended'`` while the switch is off (nothing is written: the interview
    waits); or ``'revoked'``: the project is archived or unusable, or the inviter lost
    ``interviews.invite`` there or is disabled. A revocation is stored on the link first
    (``revoked_by`` names the re-check), audited and saved as a narrowing, so whichever caller comes
    next sees the same outcome. (Lock held.) ``unusable`` is the handler's ``_unusable``, answering a
    verdict or None; a backend without the rule has none.
    """
    if enabled is not True:
        return 'suspended'
    project = (service.state.get('projects') or {}).get(project_id)
    if not isinstance(project, dict) or project.get('archived'):
        cause = RECHECK_ARCHIVED
    elif unusable is not None and unusable(project_id) is not None:
        cause = RECHECK_UNUSABLE
    elif not _inviter_holds(service, record):
        cause = RECHECK_INVITER
    else:
        return 'open'
    _end_by(service, record, cause)
    _narrowing(service, request_id, 'interviews.revoked', project_id=project_id,
               reason='interview=%s link=%s %s' % (record['interview_id'], record['id'], cause))
    return 'revoked'


def _open_count(service, project_id, moment):
    """(Lock held.) The project's open interviews: its links that are bound and within their session life."""
    return sum(1 for record in links(service).values()
               if record['project'] == project_id and status(service, record, moment) == 'bound'
               and not _bound_session_expired_absolute(service, record, moment))


def _nonce_live(record, nonce, moment):
    """Whether ``nonce`` is the page's own, still within its two minutes."""
    return (record['bind_nonce_hash'] is not None and moment < record['bind_nonce_until']
            and secrets.compare_digest(record['bind_nonce_hash'], token_hash(nonce)))


def _session_secrets(service, record, nonce, moment):
    """A fresh guest token (answered once, for the cookie) and CSRF value for ``record``; the nonce's
    hash and its deadline go on the record with them, so the page may retry its bind once."""
    guest_token = new_token()
    record['bound_session_hash'] = token_hash(guest_token)
    record['bound_csrf'] = secrets.token_urlsafe(32)
    record['bind_nonce_hash'] = token_hash(nonce)
    record['bind_nonce_until'] = moment + BIND_NONCE_TTL
    return guest_token


def _bind_answer(service, record, interview):
    """A bind's answer (1.3 step 3): the CSRF value and the intro, with the label and the inviter's
    name the view held back while a code was needed. The guest token goes to the cookie alone."""
    return {'link': record['id'], 'state': 'bound', 'csrf': record['bound_csrf'], 'intro': interview['intro'],
            'label': record['label'], 'inviter': str(_name_of(service, record['inviter']))[:ID_MAX]}


def bind(service, payload, *, folder_of, source, user_agent, enabled, unusable, request_id, limits=None):
    """Start the interview: the one change that makes a pending link bound (1.3 step 3, G4).

    Called after ``check_transport``. Under ``store.lock``, in order: the record by the token's hash
    (404 ``link_not_found``, a miss); its state: a bound link answers ``link_used`` unless its own
    nonce retries within the two minutes (a fresh token and CSRF value replace both and the nonce is
    used up, in one widening: the one retry); an ended link is a 410; ``interview_decision`` (which
    may revoke the link first); the check code, each wrong one counted and saved (403
    ``check_code_refused``) and the fifth ending the link (410 ``link_ended``, G13); the project's
    open cap (409 ``too_many_open``); then the bind in ONE ``Service._widening``: the record, the audit line and
    the folder's confirmation of the binding when the code was used (the folder first, written back
    when the record's save fails). A failed save undoes all of it, so no cookie is issued for a link
    the file still calls pending. Answers ``(body, guest token for the link's cookie)``.
    """
    token, nonce, code = payload.get('token'), payload.get('nonce'), payload.get('code')
    if not _matches(nonce, NONCE):
        raise invalid('The bind nonce must be 22-128 URL-safe characters the page makes once.')
    if code is not None and not _matches(code, CODE):
        raise invalid('The check code is six digits.')
    if enabled is not True:
        raise _guest_off()
    limits = traffic_limits(limits)
    with service.store.lock:
        _group, misses = _guest_attempt(service, source, limits)
        try:
            digest, record = _by_token(service, token)
        except HttpError:
            _guest_miss(service, misses, limits)
            raise
        moment = service._expiry_now()
        state_now = status(service, record, moment)
        if state_now == 'bound':
            if _nonce_live(record, nonce, moment):
                if interview_decision(service, record['project'], record, enabled=enabled, unusable=unusable,
                                      request_id=request_id) != 'open':
                    raise HttpError(410, 'link_ended', LINK_ENDED % ('revoked', _ask(service, record)))
                interview = _meta(folder_of(record['project']), record['interview_id'])
                if interview['state'] != 'open':
                    raise HttpError(410, 'interview_closed', INTERVIEW_CLOSED)
                # The retry's rotation and the nonce's clear are ONE change: remembered before
                # either is made, so a failed save takes both back together (1.3 step 4).
                with service._widening() as change:
                    change.remember(service.state['interview_links'], digest)
                    guest_token = _session_secrets(service, record, nonce, moment)
                    record['bind_nonce_hash'] = None
                    record['bind_nonce_until'] = None
                    check_record(record)
                    change.save()
                return _bind_answer(service, record, interview), guest_token
            _guest_miss(service, misses, limits)
            _remember_refused_bind(service, record)
            _guest_audit(service, record, 'bind_refused', request_id, persist=record['bound_session_hash'] is not None)
            raise HttpError(409, 'link_used', LINK_USED % _ask(service, record))
        if state_now != 'pending':
            _guest_miss(service, misses, limits)
            if state_now == 'expired':
                _guest_audit(service, record, 'expired', request_id)
            raise HttpError(410, 'link_ended', LINK_ENDED % (state_now, _ask(service, record)))
        if interview_decision(service, record['project'], record, enabled=enabled, unusable=unusable,
                              request_id=request_id) != 'open':
            raise HttpError(410, 'link_ended', LINK_ENDED % ('revoked', _ask(service, record)))
        if record['check_code_hash'] is None:
            if code is not None:
                raise invalid(CODE_NOT_NEEDED)
        elif code is None or not verify_password(record['check_code_hash'], code):
            _guest_miss(service, misses, limits)
            record['check_code_misses'] += 1
            misses = record['check_code_misses']
            ended = misses >= CHECK_CODE_MAX_MISSES
            if ended:
                _end_by(service, record, CHECK_CODE)
            check_record(record)
            _guest_audit(service, record, 'wrong_code', request_id)
            # Each wrong code is the record's one change; the fifth is the link's end (G13).
            _narrowing(service, request_id, 'interviews.revoked' if ended else None,
                       project_id=record['project'] if ended else None,
                       reason='interview=%s link=%s %s' % (record['interview_id'], record['id'], CHECK_CODE)
                       if ended else None)
            if ended:
                raise HttpError(410, 'link_ended', CODE_GONE % (CHECK_CODE_MAX_MISSES, _ask(service, record)))
            raise HttpError(403, 'check_code_refused', CODE_WRONG % (CHECK_CODE_MAX_MISSES - misses))
        if _open_count(service, record['project'], moment) >= OPEN_MAX_PER_PROJECT:
            raise HttpError(409, 'too_many_open', TOO_MANY_OPEN % (OPEN_MAX_PER_PROJECT, _ask(service, record)))
        folder = folder_of(record['project'])
        interview = _meta(folder, record['interview_id'])
        if interview['state'] != 'open':
            raise HttpError(410, 'interview_closed', INTERVIEW_CLOSED)
        # The bind is ONE change, remembered before the record is touched: a failed save takes
        # the record back as it was, and the folder's confirmation with it.
        prior = None
        try:
            with service._widening() as change:
                change.remember(service.state['interview_links'], digest)
                guest_token = _session_secrets(service, record, nonce, moment)
                record['state'] = 'bound'
                record['bound_at'] = now_iso(service._now())
                record['bound_from'] = {'address_group': address_group(source)[:ADDRESS_GROUP_MAX] if source else 'unknown',
                                        'browser_family': browser_family(user_agent)}
                record['bound_issued_at'] = moment
                record['bound_issued_raw'] = service._raw_now()
                record['bound_ttl'] = service.interview_session_absolute
                if record['check_code_hash'] is not None:
                    # The code reached the guest by another way than the link, so the binding stands confirmed.
                    record['binding_confirmed_by'] = record['inviter']
                    record['binding_confirmed_at'] = record['bound_at']
                    record['binding_confirmed_how'] = 'check code'
                check_record(record)
                if record['binding_confirmed_at'] is not None:
                    try:
                        prior, _updated = interview_store.confirm_binding(
                            folder, record['interview_id'], record['inviter'], record['bound_at'], 'check code',
                            replace=True)
                    except interview_store.Refusal as error:
                        raise _refused(error) from None
                change.save()
        except BaseException:
            if prior is not None:
                try:
                    interview_store.write_interview(folder, prior)
                except Exception:
                    pass
            raise
        _audit_bound(service, record, request_id)
        return _bind_answer(service, record, interview), guest_token


def _session_expired(service, folder, record, moment):
    """(Lock held.) Whether the guest session of ``record`` is past its absolute life or its idle one,
    each on both clocks. The idle one is refreshed only by an answer, a skip or a real pause."""
    if service._expired(moment, expires_at=record['bound_issued_at'] + record['bound_ttl'],
                        issued_raw=record['bound_issued_raw'], lifetime=record['bound_ttl']):
        return True
    last_at, last_raw = _activity(service, folder, record)
    idle = service.interview_session_idle
    return service._expired(moment, expires_at=last_at + idle, issued_raw=last_raw, lifetime=idle)


def _stamps(service):
    """The idle stamps this process keeps, by ``(project, interview)``: ``guest.json`` in memory."""
    stamps = service.__dict__.get('_interview_stamps')
    if stamps is None:
        stamps = service._interview_stamps = {}
    return stamps


def _activity(service, folder, record):
    """(Lock held.) When the guest of ``record`` was last active, as ``(monotone moment, raw clock)``:
    the stamp kept in memory, else the one saved in the interview's folder, else the bind. A stamp
    older than the bind belongs to an earlier link of the interview and is not used."""
    key = (record['project'], record['interview_id'])
    entry = _stamps(service).get(key)
    if entry is None:
        try:
            saved = interview_store.read_guest_stamps(folder, record['interview_id'])
        except interview_store.Refusal as error:
            raise _refused(error) from None
        if saved is None:
            return record['bound_issued_at'], record['bound_issued_raw']
        entry = dict(saved, saved_raw=service._raw_now())
        _stamps(service)[key] = entry
    if (entry['last_activity_at'] < record['bound_issued_at']
            or entry['last_activity_raw'] < record['bound_issued_raw']):
        return record['bound_issued_at'], record['bound_issued_raw']
    return entry['last_activity_at'], entry['last_activity_raw']


def _touch(service, folder, record):
    """(Lock held.) The guest was active now: the idle stamp moves, and is saved to the interview's
    folder at most every STAMP_SAVE_EVERY (a folder write, never a state write). A stamp that cannot
    be saved stays in memory, and the next one saves it: losing it only shortens the session."""
    key = (record['project'], record['interview_id'])
    stamps = _stamps(service)
    kept = stamps.get(key)
    now_raw, moment = service._raw_now(), service._expiry_now()
    entry = {'last_activity_raw': now_raw, 'last_activity_at': moment,
             'saved_at': kept['saved_at'] if kept else None, 'saved_raw': kept['saved_raw'] if kept else None}
    stamps[key] = entry
    if entry['saved_raw'] is not None and now_raw - entry['saved_raw'] < STAMP_SAVE_EVERY:
        return
    try:
        saved = {'schema_version': interview_store.SCHEMA_VERSION, 'last_activity_raw': now_raw,
                 'last_activity_at': moment, 'saved_at': now_iso(service._now())}
        interview_store.save_guest_stamps(folder, record['interview_id'], saved)
    except (interview_store.Refusal, OSError, ValueError):
        return
    entry['saved_at'], entry['saved_raw'] = saved['saved_at'], now_raw


def guest_csrf_ok(supplied, record):
    """(1.5, G20.) Whether a guest write carries the CSRF value of THIS link's session: equal by
    ``secrets.compare_digest`` to the record's ``bound_csrf``, which no other link shares. A session
    that ended holds no value, so nothing passes for it."""
    value = record['bound_csrf']
    return (isinstance(supplied, str) and supplied.isascii() and value is not None
            and secrets.compare_digest(supplied, value))


def _paused(lines):
    return bool(lines) and lines[-1]['kind'] == 'pause'


def session_lines(lines, link_id):
    """What ``GET me`` shows the guest of ``link_id`` (1.5, G14): the interview's lines from this
    session on. The lines of another link's guest (an earlier link of the interview) and what came
    before them are not this guest's to read; the member's lines since then are."""
    start = 0
    for number, line in enumerate(lines):
        if line['kind'] in interview_store.GUEST_KINDS and line.get('link_id') != link_id:
            start = number + 1
    return lines[start:]


#: What of an interviewer line the guest sees: a note never (design 2.3), and a summary as its
#: text only, never its draft items (I4).
GUEST_HIDDEN_KINDS = ('note',) + interview_store.ITEM_LINE_KINDS
GUEST_HIDDEN_FIELDS = ('drafts', 'drafts_digest', 'session_link')
#: The member lines that belong to one guest's session: written while that link was live
#: (``session_link``). One that names another session is never shown to this guest. One that names
#: none was written before r3 and follows S1's ``session_lines`` cut (``guest_messages``); from r4
#: the post route never writes an ack or a summary without a session (``check_post_target``).
SESSION_KINDS = ('ack', 'summary')


def guest_messages(lines, link_id):
    """``session_lines`` as the guest may see them: no note, no summary's draft items, and no ack or
    summary that names another session (design G14; r3, Codex R2-05). The transcript is made of these.
    An ack or summary that names no session (written before r3) follows S1's ``session_lines`` cut, as
    it did before r3; it is never offered to confirm or correct (``summary_to_confirm``)."""
    return [{field: value for field, value in line.items() if field not in GUEST_HIDDEN_FIELDS}
            for line in session_lines(lines, link_id) if line['kind'] not in GUEST_HIDDEN_KINDS
            and (line['kind'] not in SESSION_KINDS or line.get('session_link', link_id) == link_id)]


def summary_to_confirm(lines, record):
    """The summary the guest of ``record`` may see, confirm and correct (``me``, confirm, correct): the
    newest summary written in THIS link's session, the one its line names (``session_link``, set when
    a member writes it while the link is live; r3, Codex R2-04). The rule does not depend on how the
    link was filed or on whose answers came before: a summary written for this guest before their
    first answer is theirs, and no earlier session's is (design G14). A summary line that names no
    session (written before r3) belongs to no guest: it is never shown or confirmed, and the member
    writes a new one."""
    return interview_store.latest_summary([line for line in lines if line['kind'] == 'summary'
                                           and line.get('session_link') == record['id']])


def _me(record, interview, lines):
    """``GET me``'s answer (1.5): the intro, the label, whether the interview is paused, the open
    question, this session's lines (``guest_messages``) and the session's CSRF value. Step 3c fills
    the progress line ("N of M covered", design 2.3) and the summary to confirm: the newest summary
    of THIS session, as its text only (I4), or None."""
    summary = summary_to_confirm(lines, record)
    return {'link': record['id'], 'state': 'bound', 'csrf': record['bound_csrf'], 'label': record['label'],
            'intro': interview['intro'], 'paused': _paused(lines), 'progress': interview_store.progress(interview, lines) or None,
            'open_question': interview_store.open_question(lines), 'messages': guest_messages(lines, record['id']),
            'summary': None if summary is None else {
                'sequence': summary['sequence'], 'revision': summary['revision'], 'text': summary['text'],
                'created_at': summary['created_at']}}


def _bound_guest(service, link_id, cookie_token):
    record = _by_id(service, link_id)
    if not isinstance(cookie_token, str) or not cookie_token:
        raise HttpError(403, 'guest_session_refused', SESSION_REFUSED)
    if status(service, record) not in ('pending', 'bound'):
        raise HttpError(410, 'interview_closed', INTERVIEW_CLOSED)
    held = record['bound_session_hash']
    if held is None or not secrets.compare_digest(held, token_hash(cookie_token)):
        raise HttpError(403, 'guest_session_refused', SESSION_REFUSED)
    return record, held


@contextmanager
def _guest_post_lock(service, link_id, cookie_token, action, enabled, csrf, folder_of):
    if action == 'me' or enabled is not True:
        yield
        return
    with service.store.lock:
        record, _held = _bound_guest(service, link_id, cookie_token)
        project = service.state.get('projects', {}).get(record['project'])
        if (not guest_csrf_ok(csrf, record) or not isinstance(project, dict) or project.get('archived')
                or not _inviter_holds(service, record)):
            # The regular decision supplies a refusal, and can narrow web state without opening the folder.
            yield
            return
        folder = folder_of(record['project'])
        interview_id = record['interview_id']
        if _meta(folder, interview_id)['state'] != 'open':
            yield
            return
    with interview_lock(folder, interview_id):
        yield


def guest_request(service, link_id, cookie_token, action, payload, *, secure, enabled, folder_of, unusable,
                  bearer, csrf, request_id=None, limits=None):
    """The guest route family's ONE entry point (design 1.5). ``action`` is one of GUEST_ACTIONS;
    ``cookie_token`` is what the handler read of the link's own cookie (False when the header carries
    it twice); ``bearer`` says the request carried an Authorization header; ``csrf`` is its
    X-CSRF-Token. In order: TLS; the link id's form (404 ``link_not_found``, the answer an unknown
    token gets); no Authorization header (403 ``authorization_refused``); then under the lock the
    link by its id (404: an id that names no link is told so whatever cookie came, as the id is no
    secret); a request that carries no cookie of THIS link, an empty one or a doubled one (403
    ``guest_session_refused``), before the link's state is read; its state (410 ``interview_closed``
    for an ended link, whatever cookie came); its cookie's token against ``bound_session_hash`` (403
    ``guest_session_refused``); ``interview_decision`` (403 while suspended, 410 once revoked); the
    interview's record (410 when the interview is closed); the session's life on both clocks (410
    ``guest_session_expired``); the bind nonce's clear at the first request the token authenticates
    (one narrowing); then the action, a write behind ``guest_csrf_ok`` (403 ``guest_csrf_refused``).
    Every refusal carries its own code, as the store's do, so the page can tell them apart without
    reading a sentence. Answers ``(status, body, forget)``, where ``forget`` says the handler ends
    the link's cookie. Nothing else of the request is read.
    """
    if secure is not True:
        raise HttpError(403, 'https_required', HTTPS_REQUIRED)
    try:
        interview_store.check_link_id(link_id)
    except interview_store.Refusal:
        raise HttpError(404, 'link_not_found', LINK_UNKNOWN) from None
    if bearer:
        raise HttpError(403, 'authorization_refused', BEARER_REFUSED)
    if action not in GUEST_ACTIONS:
        raise not_found('No such operation')
    limits = traffic_limits(limits)
    with _guest_post_lock(service, link_id, cookie_token, action, enabled, csrf, folder_of), service.store.lock:
        record, held = _bound_guest(service, link_id, cookie_token)
        decision = interview_decision(service, record['project'], record, enabled=enabled, unusable=unusable,
                                      request_id=request_id)
        if decision == 'suspended':
            raise _guest_off()
        if decision == 'revoked':
            raise HttpError(410, 'interview_closed', INTERVIEW_CLOSED)
        folder = folder_of(record['project'])
        interview = _meta(folder, record['interview_id'])
        if interview['state'] != 'open':
            raise HttpError(410, 'interview_closed', INTERVIEW_CLOSED)
        if _session_expired(service, folder, record, service._expiry_now()):
            raise HttpError(410, 'guest_session_expired', SESSION_ENDED % _ask(service, record))
        if action == 'me':
            _take_slots(service, (('guest-read', link_id, held), limits['read_interval_seconds'], 1))
            # The nonce is used up only once the session is open, unexpired and accepted (G4, G19).
            if record['bind_nonce_hash'] is not None:
                record['bind_nonce_hash'] = None
                record['bind_nonce_until'] = None
                check_record(record)
                _narrowing(service)
            return 200, _me(record, interview, _lines(folder, record)), False
        if not guest_csrf_ok(csrf, record):
            raise HttpError(403, 'guest_csrf_refused', CSRF_REFUSED)
        lines = _lines(folder, record)
        if action == 'forget':
            try:
                interview_store.check_client_operation_id(payload.get('operation_id'))
            except interview_store.Refusal as error:
                raise _refused(error) from None
            _take_slots(service, (('guest-forget', link_id, held), limits['forget_interval_seconds'], 1))
            # The interview pauses with the guest's leaving (1.5): the line goes to the folder first,
            # as a line does, then the session's hash and CSRF value go from the record.
            if not _paused(lines):
                try:
                    interview_store.guest_post(folder, record['interview_id'], 'pause', '', payload.get('operation_id'),
                                               record['id'], guest_name(service, record), now=service._now())
                except interview_store.Refusal as error:
                    raise _refused(error) from None
            record['bound_session_hash'] = None
            record['bound_csrf'] = None
            record['bind_nonce_hash'] = None
            record['bind_nonce_until'] = None
            check_record(record)
            _narrowing(service)
            return 200, {'link': record['id'], 'state': 'bound', 'forgotten': True}, True
        if action == 'confirm':
            return _confirm(service, folder, record, held, lines, payload, limits, request_id)
        if action == 'pause' and _paused(lines):
            # Already paused: no line, and the idle limit is not refreshed (G15).
            if record['bind_nonce_hash'] is not None:
                record['bind_nonce_hash'] = None
                record['bind_nonce_until'] = None
                check_record(record)
                _narrowing(service)
            return 200, {'line': None, 'paused': True, 'replayed': False}, False
        if action == 'correct' and summary_to_confirm(lines, record) is None:
            # Only a summary of this session can be corrected, as only one can be confirmed: a
            # re-issued link's guest never learns or answers an earlier session's summary (G14; r2, F3).
            raise HttpError(409, 'no_summary', NO_CORRECTION)
        operation = payload.get('operation_id')
        if not any(line['operation_id'] == operation for line in lines):
            if sum(line['kind'] in interview_store.GUEST_KINDS for line in lines) >= limits['writes_per_interview']:
                raise conflict('This interview has reached its guest message limit.')
            _take_slots(service, (('guest-write', link_id, held), limits['write_interval_seconds'], 1))
        text = payload.get('text', '') if action in ('skip', 'pause') else payload.get('text')
        try:
            line = interview_store.guest_post(
                folder, record['interview_id'], GUEST_LINE_KIND.get(action, action), text,
                payload.get('operation_id'), record['id'], guest_name(service, record), now=service._now())
        except interview_store.Refusal as error:
            raise _refused(error) from None
        # Spend the bind nonce only once the write itself succeeded (G4, G19).
        if record['bind_nonce_hash'] is not None:
            record['bind_nonce_hash'] = None
            record['bind_nonce_until'] = None
            check_record(record)
            _narrowing(service)
        if not line['replayed']:
            _touch(service, folder, record)
        return 200, {'line': line, 'paused': action == 'pause', 'replayed': line['replayed']}, False


def _digest(service, record):
    """(Lock held.) The key of ``record`` in the state's links."""
    return next(digest for digest, kept in service.state['interview_links'].items() if kept is record)


def provenance(service, record):
    """The one line every item of a confirmed summary carries (design 1.8 [S8]): who answered, who
    invited them, and whether and how a member confirmed the binding."""
    label, inviter = record['label'], _name_of(service, record['inviter'])
    if record['binding_confirmed_at'] is None:
        line = "answered by whoever opened %s's link, invited by %s" % (label, inviter)
    elif record['binding_confirmed_how'] == 'check code':
        line = ('answered by guest %s, invited by %s, binding confirmed by the check code at %s'
                % (label, inviter, record['binding_confirmed_at']))
    else:
        line = ('answered by guest %s, invited by %s, binding confirmed by %s at %s'
                % (label, inviter, _name_of(service, record['binding_confirmed_by']), record['binding_confirmed_at']))
    return _CONTROL.sub(' ', line)[:interview_store.PROVENANCE_MAX]


def transcript(record, interview, lines):
    """The guest's own copy of the interview, handed over once, with the confirm (design 2.5): what
    ``GET me`` showed them, as plain text. No note and no draft item (I4)."""
    parts = ['Interview: %s' % record['label'], '']
    said = {'question': 'Question', 'ack': 'Note', 'answer': 'Your answer', 'correction': 'Your correction',
            'summary': 'Summary'}
    for line in guest_messages(lines, record['id']):
        if line['kind'] == 'skip':
            parts.append('Your answer: (skipped)')
        elif line['kind'] in said:
            parts.append('%s: %s' % (said[line['kind']], line['text']))
    return '\n'.join(parts).strip() + '\n'


def _confirm(service, folder, record, held, lines, payload, limits, request_id):
    """(interview_lock, then store.lock, held by ``guest_request``, which has re-checked in THIS section
    that the link is bound to this session, the decision holds and the interview is open: C3.) The
    guest confirms the end summary they read (design 2.5 steps 5-6):

    1. the summary named must be the newest of this session (409 ``no_summary`` / ``summary_changed``);
    2. ONE widening: the link is ``finished`` with its receipt (``confirmed_summary_sequence``,
       ``confirmed_drafts_digest``), the session ends, and the interviewer's fenced credential, if
       the link names one, is revoked. A failed save takes it all back and nothing else is written;
    3. the items and the completion marker (``interview_store.add_items``), the interview closed,
       and ``items_complete_at`` saved. A failure here leaves a finished link whose receipt is not
       complete: the next member read completes it (``complete_items``, C6).

    Answers the finished state and the guest's transcript, and ends the link's cookie."""
    try:
        interview_store.check_client_operation_id(payload.get('operation_id'))
    except interview_store.Refusal as error:
        raise _refused(error) from None
    sequence = payload.get('summary_sequence')
    if type(sequence) is not int or sequence < 1:
        raise invalid('summary_sequence must be a positive whole number')
    _take_slots(service, (('guest-write', record['id'], held), limits['write_interval_seconds'], 1))
    summary = summary_to_confirm(lines, record)
    if summary is None:
        raise HttpError(409, 'no_summary', NO_SUMMARY)
    if summary['sequence'] != sequence:
        raise HttpError(409, 'summary_changed', interview_store.SUMMARY_CHANGED_MESSAGE)
    interview = _meta(folder, record['interview_id'])
    handed = transcript(record, interview, lines)
    digest = _digest(service, record)
    when = now_iso(service._now())
    with service._widening() as change:
        change.remember(service.state['interview_links'], digest)
        credential_id = record['interviewer_credential_id']
        credentials = service.state.get('credentials', {})
        credential = credentials.get(credential_id) if credential_id else None
        if is_fenced(credential) and credential.get('revoked') is not True:
            change.remember(credentials, credential_id)
            credentials[credential_id] = dict(credential, revoked=True)
        record['state'] = 'finished'
        record['finished_at'] = when
        record['bound_session_hash'] = None
        record['bound_csrf'] = None
        record['bind_nonce_hash'] = None
        record['bind_nonce_until'] = None
        record['confirmed_summary_sequence'] = sequence
        record['confirmed_drafts_digest'] = summary['drafts_digest']
        check_record(record)
        change.save()
    _guest_audit(service, record, 'confirmed', request_id)
    try:
        _complete(service, folder, record)
    except Exception:
        # The confirm is committed and saved: whatever stops the items here (a folder that cannot be
        # read or written, a save that fails) leaves the receipt incomplete, and the next member read
        # completes it (C6). The guest's answer is the same either way.
        pass
    return 200, {'link': record['id'], 'state': 'finished', 'summary_sequence': sequence,
                 'transcript': handed}, True


def _complete(service, folder, record):
    """(interview_lock, then store.lock, held.) Write the items of a finished link's confirmed summary,
    close the interview and save ``items_complete_at``: idempotent by stable id, so a second run, or
    one after a crash anywhere in it, writes only what is missing. A summary that is not the one the
    receipt names (its digest differs, or it is gone), or a newer summary after it (``add_items``' 409
    ``summary_changed``), is a recovery fault: ``recovery_fault_at`` is set and audited once, every
    reader sees it (``recovery_fault``) and the inviter is told (``_notices``). Answers 'complete', 'damaged' or
    'stalled' (the folder could not be written: the next read tries again)."""
    lines = _lines(folder, record)
    sequence = record['confirmed_summary_sequence']
    summary = next((line for line in lines if line['kind'] == 'summary' and line['sequence'] == sequence), None)
    marker = interview_store.completion_marker(lines)
    if (summary is None or summary['drafts_digest'] != record['confirmed_drafts_digest']
            or (marker is not None and marker['summary_sequence'] != sequence)):
        return _recovery_damaged(service, record, sequence)
    try:
        interview_store.add_items(folder, record['interview_id'], sequence, provenance(service, record))
        interview_store.close(folder, record['interview_id'])
    except interview_store.Refusal as error:
        if error.code == 'summary_changed':
            return _recovery_damaged(service, record, sequence)
        return 'stalled'
    except OSError:
        return 'stalled'
    with service._widening() as change:
        change.remember(service.state['interview_links'], _digest(service, record))
        record['items_complete_at'] = now_iso(service._now())
        record['recovery_fault_at'] = None
        check_record(record)
        change.save()
    return 'complete'


def _recovery_damaged(service, record, sequence):
    """(Locks held.) Set ``recovery_fault_at`` and audit it, once; answers 'damaged'."""
    if record['recovery_fault_at'] is None:
        with service._widening() as change:
            change.remember(service.state['interview_links'], _digest(service, record))
            record['recovery_fault_at'] = now_iso(service._now())
            check_record(record)
            service.audit(None, None, 'interviews.recovery', 'damaged', project_id=record['project'],
                          reason='interview=%s link=%s summary=%d' % (record['interview_id'], record['id'],
                                                                     sequence))
            change.save()
    return 'damaged'


def _incomplete(service, project_id, interview_id):
    """(Lock held.) The interview's finished link whose receipt is not complete, or None."""
    return next((record for record in _of_interview(links(service), project_id, interview_id)
                 if record['state'] == 'finished' and record['items_complete_at'] is None), None)


def complete_items(service, folder, project_id, interview_id, *, enabled):
    """C6: on a member's read, after the reader check (``reader_lines``), complete the items of the
    interview's finished link whose receipt is not complete (S1 step 4 only: no other recovery runs,
    and none at start). Nothing runs while interview links are switched off. Under the interview's
    lock, then ``store.lock``, the link is found again, so two reads complete it once. A save that
    fails is the read's 500, as any failed save of a read's change is."""
    if enabled is not True:
        return None
    with service.store.lock:
        if _incomplete(service, project_id, interview_id) is None:
            return None
    with interview_lock(folder, interview_id), service.store.lock:
        record = _incomplete(service, project_id, interview_id)
        if record is None:
            return None
        return _complete(service, folder, record)


def _lines(folder, record):
    try:
        return interview_store.load_lines(folder, record['interview_id'])
    except interview_store.Refusal as error:
        raise _refused(error) from None


def guest_name(service, record):
    """How the service names the guest on every line (1.8): "LABEL (guest, invited by INVITER)", from the
    link record and never from text."""
    return ('%s (guest, invited by %s)' % (record['label'], _name_of(service, record['inviter'])))[:ID_MAX]
