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

This first part is the record: the ids, the fields, what each state requires of them, the label a
guest is named by, and ``status``.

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

import interview_store
from http_auth import HttpError, invalid, needs_rehash, new_token, now_iso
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
