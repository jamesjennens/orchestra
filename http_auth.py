#!/usr/bin/env python3
"""Identity, authorization and persistence core for the office HTTP transport.

The HTTP adapter (``http_service.py``) owns the wire protocol; this module owns the
security boundary described in ``docs/HTTP_TRANSPORT_DESIGN.md``:

* local accounts with a memory-hard password verifier (stdlib ``scrypt``),
* server-side browser sessions (hashed, idle + absolute expiry, revocation, CSRF),
* project-scoped worker credentials whose secret is shown once and stored hashed,
* single-use password-reset values,
* auth expiry (session idle and absolute, worker credentials, reset values) evaluated on
  a monotone clock, ``max(raw now, RecordStore high_water)``, so a backward clock step
  can never revive an expired item while a forward step still fails closed, *and* on the
  raw clock as a real-lifetime bound, so a floor pinned ahead by a corrected forward jump
  cannot stretch an item's real lifetime either,
* project membership and the owner/contributor/viewer action matrix,
* server-derived principals with actor labels treated as attribution only,
* idempotency records bound to principal + project + route with a separate request
  hash, including explicit unknown-outcome reconciliation,
* an append-only audit stream that never records a secret.

Only the Python standard library is used, and nothing here imports ``fcntl`` or any
POSIX-only module, so the same code runs on a Windows workstation and a Linux office
service. Authorization state is one JSON document written with an atomic replace;
idempotency receipts and canonical result replays live in a SQLite record store beside
it (:class:`RecordStore`) with time-only retention, so the JSON document no longer
grows with the number of keyed operations and no keyed operation rewrites it.
The deployment uses one HTTP writer. The store also detects committed changes
from another process and refuses a write based on a superseded snapshot.
"""
import hashlib
import heapq
import copy
import calendar
import itertools
from collections import Counter, OrderedDict, namedtuple
from contextlib import contextmanager, nullcontext
import hmac
from server_address import ps_quote, sh_quote
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing
import sys
import threading
import time
import unicodedata
import weakref
from pathlib import Path

import claim_limit
import nudge_messages
import nudges
from http_authority import (ALL_CAPABILITIES, CAP_ACCOUNTS_ADMIN, CAP_AGENT_SELF, CAP_AGENTS, CAP_APPROVE,
                            CAP_CHECKPOINTS, CAP_FEEDBACK, CAP_NUDGE_CARRY, CAP_PROJECT_ADMIN, CAP_PROPOSALS, NUDGES_SCOPE,
                            CAP_STANDARDS_VERIFY, VERIFY_SCOPE,
                            CAP_ROOMS_POST, CAP_INTERVIEWS_INVITE, FENCED_SCOPES,
                            CAP_PROJECT_CREATE, CAP_PROJECT_HOST_CREATE, CAP_READ, CAP_RECORDS,
                            CAP_REVIEWS, CAP_TASKS,
                            CAP_COORDINATE, CAP_RELEASE, still_coordinates, account_in_project, coordinator_grant, release_grant, grant_issuer_holds,
                            GRANT_LIMIT_DEFAULT, GRANT_LIMIT_MAX, created_projects, project_grant,
                            CREDENTIAL_FORBIDDEN_CAPABILITIES, CREDENTIAL_SCOPES, RANK,
                            ROLE_CAPABILITIES, ROLES, SCOPE_CAPABILITIES, SCHEMA_VERSION,
                            JOURNAL_MAX_SKEW_SECONDS, JOURNAL_SUSPECT_SETTLE_SECONDS,
                            CREDENTIAL_EXPIRED_MESSAGE, CREDENTIAL_MAX_AGE_DAYS,
                            CREDENTIAL_REVOKED_MESSAGE, CREDENTIAL_TTL_SECONDS,
                            credential_age_expired, credential_expiry_cap,
                            AuthorityDenied, authority_request, clock_advance,
                            clock_persist, clock_report, clock_state,
                            clock_trusted, decide, file_lock,
                            actor_person as http_actor_person,
                            actor_parties as full_actor_parties, namespace_holds)
import http_authority
from regular_file import open_regular
import lanes

# Password verifier policy. n=2**14, r=8 needs ~16 MiB per hash; scrypt is the
# memory-hard scheme available in the standard library without third-party wheels.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
SCRYPT_DKLEN, SCRYPT_SALT = 32, 16
#: The installation's password rule (kittrial-5bb.363). The minimum is a setting, from
#: MIN_PASSWORD (1) up; its default is DEFAULT_PASSWORD_MIN (below). The maximum is a bound on the work
#: one request may ask for, not a policy about what a password should look like.
MIN_PASSWORD, MAX_PASSWORD = 1, 1024
#: The installation's password minimum when nothing sets one (kittrial-5bb.547, restoring the
#: owner's decision; it was 1 in kittrial-5bb.363 and 12 in kittrial-5bb.501). MIN_PASSWORD stays the
#: lowest value an installation may choose; a password already stored is never checked against either.
DEFAULT_PASSWORD_MIN = 5

# Provisional local lifecycle defaults from the reviewed design, all configurable
# at the Service boundary.
SESSION_IDLE_SECONDS = 30 * 60
SESSION_ABSOLUTE_SECONDS = 12 * 60 * 60
#: The bounds of an installation's session limits (kittrial-5bb.330). The idle window is
#: 5 minutes to 24 hours and the absolute limit 1 hour to 7 days, and the absolute limit is
#: never shorter than the idle window. The settings are read in whole minutes and hours;
#: the Service keeps and compares them in seconds. Nothing is clamped: a value outside the
#: bounds is refused when the setting is read, and an installation that sets neither keeps
#: the two defaults above exactly as they were.
SESSION_IDLE_MIN_MINUTES, SESSION_IDLE_MAX_MINUTES = 5, 24 * 60
SESSION_ABSOLUTE_MIN_HOURS, SESSION_ABSOLUTE_MAX_HOURS = 1, 7 * 24
#: The one sentence both setting surfaces refuse with, so the web service's flags and the
#: office configuration say the same thing and never clamp a value into the bounds.
SESSION_LIMIT_SENTENCE = (
    'Refusing the session limits: the idle limit must be a whole number of minutes from %d to '
    '%d (5 minutes to 24 hours), the absolute limit a whole number of hours from %d to %d '
    '(1 hour to 7 days), and the absolute limit must not be shorter than the idle limit '
    '(got idle %r and absolute %r).')
AGENT_CREDENTIAL_DAYS_DEFAULT = 30
AGENT_CREDENTIAL_WARNING_DAYS_DEFAULT = 14
AGENT_CREDENTIAL_URGENT_DAYS_DEFAULT = 3
#: The same ceiling the shared read cap applies (kittrial-5bb.294 item 4): one source.
AGENT_CREDENTIAL_DAYS_MAX = CREDENTIAL_MAX_AGE_DAYS
_AGENT_LIFETIME_DEFAULT = object()
_AGENT_CREDENTIAL_POLICIES = {
    'office': {
        'agent_credential_days': 30,
        'agent_credential_warning_days': AGENT_CREDENTIAL_WARNING_DAYS_DEFAULT,
        'agent_credential_urgent_days': AGENT_CREDENTIAL_URGENT_DAYS_DEFAULT,
        'agent_credential_extend_all': False,
        'revoke_agent_credentials_on_account_change': True,
    },
    'home': {
        'agent_credential_days': 365,
        'agent_credential_warning_days': AGENT_CREDENTIAL_WARNING_DAYS_DEFAULT,
        'agent_credential_urgent_days': AGENT_CREDENTIAL_URGENT_DAYS_DEFAULT,
        'agent_credential_extend_all': True,
        'revoke_agent_credentials_on_account_change': False,
    },
}
AGENT_CREDENTIAL_POLICY_FIELDS = tuple(_AGENT_CREDENTIAL_POLICIES['office'])
AGENT_CREDENTIAL_PROFILES = tuple(_AGENT_CREDENTIAL_POLICIES)
_RAW_READING_UNSET = object()
RESET_TTL_SECONDS = 30 * 60
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
LOGIN_WINDOW_SECONDS = 5 * 60
LOGIN_MAX_ATTEMPTS = 10
#: Beside the count per (account, source group) above, two aggregate counts (kittrial-5bb.501):
#: failures against one account from anywhere, and failures from one source group against
#: any account. Over its limit, a count does not refuse for good: it lets one checked attempt
#: through per slot and answers 429 with Retry-After for the rest (docs/HTTP_TRANSPORT_DESIGN.md s4).
ACCOUNT_FAIL_LIMIT = 30
ACCOUNT_FAIL_WINDOW = 15 * 60
ACCOUNT_SLOT_SECONDS = 20
SOURCE_FAIL_LIMIT = 100
SHARED_SOURCE_FAIL_LIMIT = 300        # the address everybody arrives from (the SSH tunnel)
SOURCE_FAIL_WINDOW = 15 * 60
SOURCE_SLOT_SECONDS = 5
#: On the SHARED source (the SSH tunnel) an over-limit pair slows instead of refusing (kittrial-5bb.501 r2):
#: one checked attempt per this many seconds, about 180 an hour per account.
PAIR_SLOT_SECONDS = 20
#: A source group that signed in to an account this recently is "known" to it, and skips both aggregate counts.
KNOWN_SOURCE_SECONDS = 30 * 24 * 60 * 60
KNOWN_SOURCES_PER_ACCOUNT = 4
#: Every sign-in map holds at most this many keys; see _count_add for what happens at the cap.
THROTTLE_KEY_CAP = 10000
SHARED_SOURCE_KEY = '(shared)'        # not an address, so no client's group can equal it
#: Account lookups (``GET /v1/accounts/lookup``) one principal may make per window. Any
#: session can create a project and so administer one; the bound keeps the exact-match
#: lookup from becoming a fast username enumerator. Every lookup is also audited.
LOOKUP_WINDOW_SECONDS = 10 * 60
LOOKUP_MAX_PER_WINDOW = 20
AUDIT_LIMIT = 10000
#: An agent's history on the web (kittrial-5bb.365): at most this many events, newest first.
AGENT_HISTORY_MAX = 50
#: How long a committed canonical result stays replayable in the record store. It is a
#: time-only retention: nothing is ever evicted by entry count or serialized bytes, and
#: once this window has closed the record is dropped, after which the durable endpoint
#: operation journal still refuses or replays the same identity instead of repeating it.
RESULT_RETENTION_SECONDS = 24 * 60 * 60
#: SQLite sidecar holding the idempotency receipts and committed results, beside the
#: service state document. Both used to live inside the JSON document with a count/byte
#: eviction (results) or unbounded growth (idempotency).
RECORD_STORE_SUFFIX = '.records.sqlite3'
#: kittrial-5bb.607: the fenced credentials. On disk a credential with a fenced scope is kept only under these two
#: keys, never under ``credentials`` / ``credential_tokens``, so an older kit's one lookup cannot find it. In memory
#: the store merges them back, so every reader of the credentials sees one set.
FENCED_KEYS = ('fenced_credentials', 'fenced_credential_tokens')
# kittrial-5bb.607 r2: the writer record and the one read-only state loader live in http_authority, which the
# endpoint shares; the Store adds the writes (the record before and after each replace) and saves a suspension.
from http_authority import (CREDENTIAL_SUSPENDED_MESSAGE, WRITER_KIT, WRITER_SCHEMA, WRITER_SUFFIX,  # noqa: E402
                            has_ordinary_scopes, is_fenced, mark_suspended, merge_fenced, parse_state_document,
                            read_writer_record, writer_entries_match, writer_entry, writer_trusted_entry)


def split_fenced(state):
    """The document to write: fenced credentials under their own keys. ``state`` is not changed."""
    fenced = {key: value for key, value in state['credentials'].items() if is_fenced(value)}
    if not fenced:
        return state, False
    document = dict(state)
    document['credentials'] = {key: value for key, value in state['credentials'].items() if key not in fenced}
    document['credential_tokens'] = {digest: key for digest, key in state['credential_tokens'].items()
                                     if key not in fenced}
    document['fenced_credentials'] = fenced
    document['fenced_credential_tokens'] = {digest: key for digest, key in state['credential_tokens'].items()
                                            if key in fenced}
    return document, True


def write_writer_record(path, entries):
    """Write the schema-2 writer record beside ``path`` atomically, mode 0600 (kittrial-5bb.607 r2)."""
    target = Path(str(path) + WRITER_SUFFIX)
    temporary = target.with_name('%s.%d.%s.tmp' % (target.name, os.getpid(), secrets.token_hex(4)))
    text = json.dumps({'schema_version': WRITER_SCHEMA, 'kit': WRITER_KIT,
                       'entries': [dict(entry) for entry in entries if entry]}) + '\n'
    try:
        # r4 (Neon NOTE-1): binary where the platform has text-mode descriptors (Windows), so no newline is changed.
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(target))
    except BaseException:
        try:
            os.unlink(str(temporary))
        except OSError:
            pass
        raise


def settled_entry(path, data):
    """The writer entry of the file at ``path`` holding ``data``, stat'ed now: after its handle is closed and,
    for the confirm, after the replace (VERIFIED condition 1: NTFS may move LastWriteTime at close).

    kittrial-5bb.607 r3 (.592 r3 condition 8): the identity is an open handle's fstat, the same call a load checks it
    with (Store._read_image), because from Python 3.12 a Windows path stat and a handle fstat can disagree."""
    handle = open_regular(Path(os.path.realpath(str(path))))
    try:
        return writer_entry(data, os.fstat(handle.fileno()))
    finally:
        handle.close()


def write_state_bytes(path, data, trusted, fenced, replace=None):
    """Replace the state file at ``path`` with ``data`` the way every kit writer of this kit does (r2, items 1-2).

    1. write a unique temporary and fsync it, and close it; 2. stat it (its identity survives the rename);
    3. while there are fenced credentials, write the pending record: ``trusted`` (the current file's entry when
    the caller trusted it) and the new entry, so a stop anywhere is no alarm; 4. replace; 5. confirm the record
    to the new entry alone, stat'ed after the replace. Nothing after the replace raises: a failed confirm keeps
    the pending record, which still names the new file. Returns the new entry (None when no record is kept).
    """
    path = Path(path)
    temporary = path.with_name('%s.%d.%s.tmp' % (path.name, os.getpid(), secrets.token_hex(4)))
    replace = replace or (lambda source: os.replace(str(source), str(path)))
    try:
        # r4 (Neon NOTE-1): binary where the platform has text-mode descriptors (Windows), so no newline is changed.
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        pending = settled_entry(temporary, data) if fenced else None
        if fenced:
            write_writer_record(path, [trusted, pending] if trusted and trusted != pending else [pending])
        replace(temporary)
    except BaseException:
        try:
            os.unlink(str(temporary))
        except OSError:
            pass
        raise
    if not fenced:
        return None
    return confirm_writer_record(path, data, pending)


def confirm_writer_record(path, data, pending):
    """Step 5: the record names the replaced file alone. Never raises; returns the entry the record now trusts."""
    try:
        written = settled_entry(path, data)
        write_writer_record(path, [written])
        return written
    except Exception as error:                     # the pending pair stays; it names this file too
        try:
            print('The writer record of %s was not confirmed (%s); the pending record names the new file.'
                  % (ascii(str(path)), ascii(str(error)[:200])), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return pending


# Personal-agent bounds and defaults (kittrial-5bb.22). An agent is a personal
# identity owned by one user, not a project role; every field is a bounded,
# free-text hint the server stores and never executes.
AGENT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}')
AGENT_PROJECT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
AGENT_TOOL_MAX = 120
AGENT_MODEL_MAX = 120
AGENT_MODEL_HISTORY_MAX = 32
AGENT_MACHINE_MAX = 120
AGENT_NOTES_MAX = 1000
AGENT_DIRECTORY_MAX = 512
AGENT_PROJECTS_MAX = 64
AGENT_MAX_PER_OWNER = 100
AGENT_MAX_CREDENTIALS = 20
#: How many credentials that no longer work (revoked or expired) are kept per agent, the newest
#: ones, as the short history its card shows. Older ones are deleted from the state: the issue and
#: revocation metadata remain in the shared audit tail, capped by AUDIT_LIMIT.
AGENT_DEAD_CREDENTIALS_KEPT = 5
AGENT_DEFAULT_SCOPES = ('tasks', 'checkpoints', 'reviews', 'feedback')
AGENT_CONFIG_PATH = '.orchestra/agent.json'
AGENT_GUIDE_PATH = '.orchestra/AGENT.md'
AGENT_GITIGNORE_LINE = '.orchestra/'
#: The per-agent limit on claimed, undelivered tasks (kittrial-5bb.276). The
#: default, the editable bounds and the wording live in ``claim_limit``, so the
#: route, the owner's page and the gate cannot disagree about any of them.
CLAIM_LIMIT_DEFAULT = claim_limit.DEFAULT_LIMIT

AGENT_SECRET_ENV = 'ORCHESTRA_AGENT_SECRET'


def agent_slug(name):
    """File-name-safe slug of an agent name: lowercase ``[a-z0-9-]``, at most 40 chars.

    Must stay identical to ``slug()`` in ``web/js/agentSetup.js`` (tests compare them).
    """
    slug = re.sub(r'[^a-z0-9]+', '-', str(name or '').lower()).strip('-')[:40].strip('-')
    return slug or 'agent'


def agent_secret_file(name):
    """Where the owner keeps one agent's secret: a per-agent curl config file in the
    user profile holding one ``header = "Authorization: Bearer <secret>"`` line.

    Owner's practical update of 2026-09-29 (supersedes the "VS Code secret storage or
    OS credential store first" wording of owner decision 9 on kittrial-5bb.22): an
    agent running in VS Code cannot read those stores, but curl reads this file with
    ``-K``, so the secret never reaches a command line, the agent folder or Git.
    """
    file_name = '.orchestra-agent-%s.curlrc' % agent_slug(name)
    return {'name': file_name,
            'windows': '%USERPROFILE%\\' + file_name,
            'windows_powershell': '$env:USERPROFILE\\' + file_name,
            'posix': '~/' + file_name}

# Capabilities are the single authority vocabulary for every route. A route names
# the capability it needs; the Service decides whether the live principal holds it.
# Roles grant capabilities to interactive sessions; credential scopes grant a
# strictly smaller set that can never include administration or approval. The
# vocabulary and the decision function live in ``http_authority`` so the canonical
# endpoint can apply exactly the same rule immediately before an effect.
PERIODS = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?$')


# --------------------------------------------------------------------------- errors
class HttpError(Exception):
    """An error that maps to one clean JSON response. Never carries a secret."""

    def __init__(self, status, code, message, detail=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail

    #: Optional: every problem a refusal found, one sentence each (kittrial-5bb.113). It is
    #: beside ``detail``, which keeps its text, so a client that reads ``detail`` is unaffected.
    problems = None

    def body(self, request_id):
        error = {'code': self.code, 'message': self.message}
        if self.detail is not None:
            error['detail'] = self.detail
        if self.problems:
            error['problems'] = list(self.problems)
        return {'error': error, 'request_id': request_id}


def unauthenticated(message='Authentication required'):
    return HttpError(401, 'unauthenticated', message)


def forbidden(message='Not permitted', detail=None):
    return HttpError(403, 'forbidden', message, detail)


def not_found(message='Not found'):
    return HttpError(404, 'not_found', message)


def conflict(message, detail=None):
    return HttpError(409, 'conflict', message, detail)


def too_large(message='Payload too large'):
    return HttpError(413, 'payload_too_large', message)


def invalid(message, detail=None):
    return HttpError(422, 'invalid_payload', message, detail)


def unsupported(message='Unsupported media type'):
    return HttpError(415, 'unsupported_media_type', message)


def not_implemented(message='Not implemented'):
    return HttpError(501, 'not_implemented', message)


def throttled(message='Too many attempts'):
    return HttpError(429, 'rate_limited', message)


def uncertain(message='Outcome unknown'):
    return HttpError(503, 'uncertain', message)


#: Said on every route when the server was occupied (kittrial-5bb.149). It names no lock and no
#: path, and it does not say that nothing was done: that is true for almost every route, and
#: was exactly what was untrue for a creation whose project was already made.
BUSY = 'The server is busy and this request was not completed. Send it again in a moment.'


def busy(message=BUSY, retry_after=30):
    """503 for a request that was not completed because the server was occupied: safe to send again.

    Unlike ``uncertain`` there is no outcome to reconcile. ``retry_after`` becomes the
    ``Retry-After`` header.
    """
    error = HttpError(503, 'busy', message)
    error.retry_after = retry_after
    return error


# --------------------------------------------------------------------- token helpers
def new_token():
    return secrets.token_urlsafe(32)


def token_hash(token):
    if not isinstance(token, str) or not token:
        return ''
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def request_hash(payload):
    """Canonical request hash used by the idempotency record (payload separate from key)."""
    return hashlib.sha256(canonical_json(payload).encode('utf-8')).hexdigest()


def now_iso(timestamp):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(timestamp))


def address_group(address):
    """What the limit per address counts as one client.

    An IPv4 address is itself; an IPv6 address is its /64, because one line is given a whole
    /64 and its holder can use any address in it; an IPv4 address written as IPv6
    (``::ffff:a.b.c.d``) is that IPv4 address. Anything that is not an address is itself.
    """
    text = str(address)
    try:
        parsed = ipaddress.ip_address(text.split('%', 1)[0])
    except ValueError:
        return text
    if parsed.version == 6:
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        return str(ipaddress.ip_network((int(parsed) >> 64 << 64, 64)))
    return str(parsed)


# ------------------------------------------------------------------- password verifier
class _PasswordWorker:
    """Every scrypt computation of the process runs in this one long-lived thread (kittrial-5bb.170).

    One computation takes 16 MiB. The web service serves each connection in a thread of
    its own, and the C allocator keeps a freed block of that size in the arena of the
    thread that asked for it: 190 log-in attempts on 190 connections left 3 GB resident
    (measured; with one arena, 71 MB), although the checks ran one after another. With
    one thread asking, one arena holds it: what stays is one computation's worth, however
    many connections ask and whatever the allocator's settings are.

    The caller waits for its own result; an error of the computation is raised in the
    caller, as if it had computed there. A process that forks gets a new worker.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = None
        self._thread = None
        self._pid = None

    def _start(self):
        import queue
        self._jobs = queue.Queue()
        self._pid = os.getpid()
        self._thread = threading.Thread(target=self._run, args=(self._jobs,), name='password-worker', daemon=True)
        self._thread.start()

    @staticmethod
    def _run(jobs):
        while True:
            arguments, done = jobs.get()
            try:
                done['result'] = hashlib.scrypt(arguments[0], **arguments[1])
            except BaseException as error:  # noqa: BLE001 - handed to the caller, which raises it
                done['error'] = error
            done['event'].set()

    def scrypt(self, password, **parameters):
        with self._lock:
            if self._thread is None or self._pid != os.getpid() or not self._thread.is_alive():
                self._start()
            jobs = self._jobs
        done = {'event': threading.Event()}
        jobs.put(((password, parameters), done))
        done['event'].wait()
        if 'error' in done:
            raise done['error']
        return done['result']


_PASSWORD_WORKER = _PasswordWorker()


def hash_password(password, *, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, minimum=MIN_PASSWORD):
    _validate_password(password, minimum)
    salt = os.urandom(SCRYPT_SALT)
    derived = _PASSWORD_WORKER.scrypt(password.encode('utf-8'), salt=salt, n=n, r=r, p=p,
                                      dklen=SCRYPT_DKLEN)
    return 'scrypt$%d$%d$%d$%s$%s' % (n, r, p, salt.hex(), derived.hex())


def verify_password(verifier, password):
    if not isinstance(verifier, str) or not isinstance(password, str):
        return False
    try:
        scheme, n, r, p, salt, digest = verifier.split('$')
        if scheme != 'scrypt':
            return False
        salt_bytes, expected = bytes.fromhex(salt), bytes.fromhex(digest)
        derived = _PASSWORD_WORKER.scrypt(password.encode('utf-8'), salt=salt_bytes, n=int(n),
                                          r=int(r), p=int(p), dklen=len(expected))
    except (ValueError, TypeError, MemoryError, OverflowError):
        return False
    return hmac.compare_digest(derived, expected)


def needs_rehash(verifier):
    if not isinstance(verifier, str):
        return True
    try:
        scheme, n, r, p, _, _ = verifier.split('$')
    except ValueError:
        return True
    return scheme != 'scrypt' or int(n) < SCRYPT_N or int(r) < SCRYPT_R or int(p) < SCRYPT_P


def validate_password_min_length(value):
    """The installation's password minimum: a whole number from 1 to ``MAX_PASSWORD``.

    One rule for the web service flag and the office configuration, so neither clamps
    a value to the bounds (kittrial-5bb.363). The default is ``DEFAULT_PASSWORD_MIN`` (5,
    kittrial-5bb.547); an installation may still choose any value from 1.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_PASSWORD <= value <= MAX_PASSWORD:
        raise ValueError('password_min_length must be a whole number from %d to %d'
                         % (MIN_PASSWORD, MAX_PASSWORD))
    return value


def _validate_password(password, minimum=MIN_PASSWORD):
    # A password of nothing but spaces is a mistake, not a choice: refused here for every
    # surface that sets one (change, reset redeem, bootstrap), in one sentence (5bb.363).
    if isinstance(password, str) and password and not password.strip():
        raise invalid('A password cannot be only spaces.')
    if not isinstance(password, str) or not minimum <= len(password) <= MAX_PASSWORD:
        raise invalid('Password must be %d-%d characters' % (minimum, MAX_PASSWORD))


# A fixed verifier used to spend the same work when an account does not exist, so a
# caller cannot tell "no such user" from "wrong password" by response timing.
_DUMMY_VERIFIER = None


def _dummy_verifier():
    global _DUMMY_VERIFIER
    if _DUMMY_VERIFIER is None:
        _DUMMY_VERIFIER = hash_password('orchestra-dummy-password')
    return _DUMMY_VERIFIER


def _count_recent(table, key, now, window):
    """How many times in ``window`` seconds the list under ``key`` holds; the list is pruned to them."""
    times = table.get(key)
    if not times:
        return 0
    cutoff = now - window
    fresh = [moment for moment in times if moment >= cutoff]
    if fresh:
        table[key] = fresh
    else:
        del table[key]
    return len(fresh)


def _count_add(table, key, now, window, limit, cap=THROTTLE_KEY_CAP):
    """Record one failure at ``now`` under ``key``, keeping ``table`` bounded (kittrial-5bb.501).

    A list holds at most ``limit + 1`` times, all inside the window. The table holds at most
    ``cap`` keys: at the cap a new key first sweeps the keys with nothing inside the window and,
    if the table is still full, evicts the tenth of the cap with the FEWEST recent failures (the oldest of
    those on a tie). An attacker who invents names to push a target's count out must therefore
    hold ``cap`` other keys each with at least as many failures as the target: see the numbers
    in docs/HTTP_TRANSPORT_DESIGN.md s4.
    """
    times = table.get(key)
    if times is None:
        if len(table) >= cap:
            cutoff = now - window
            for stale in [k for k, v in table.items() if not v or v[-1] < cutoff]:
                del table[stale]
            if len(table) >= cap:
                # A tenth of the cap at once, so the scan is paid once per cap/10 new keys.
                for victim in heapq.nsmallest(max(1, cap // 10), table, key=lambda k: (len(table[k]), table[k][-1])):
                    del table[victim]
        times = table[key] = []
    cutoff = now - window
    times[:] = [moment for moment in times if moment >= cutoff]
    times.append(now)
    del times[:-(limit + 1)]


# ------------------------------------------------------------------------- principal
class Principal:
    """A server-derived authenticated identity. Submitted actor labels never grant authority."""

    __slots__ = ('user_id', 'display_name', 'superuser', 'via', 'credential_id',
                 'credential_project', 'scopes', 'actor', 'csrf', 'session_hash',
                 'agent_id', '_deferred_activity', '_private_activity', 'interviewer')

    def __init__(self, user_id, display_name, superuser, via, actor, *, credential_id=None,
                 credential_project=None, scopes=(), csrf=None, session_hash=None,
                 agent_id=None, deferred_activity=None):
        self.user_id = user_id
        self.display_name = display_name
        self.superuser = superuser
        self.via = via
        self.credential_id = credential_id
        self.credential_project = credential_project
        self.scopes = tuple(scopes)
        self.actor = actor
        self.csrf = csrf
        self.session_hash = session_hash
        self.agent_id = agent_id
        self._deferred_activity = deferred_activity
        #: kittrial-5bb.674: whether the credential's agent is a flagged interviewer, read live at each authentication
        #: and refresh. The dispatcher's fence reads it (http_service.fenced_route_allowed).
        self.interviewer = False
        #: kittrial-5bb.207 addendum 2 (MUST-1): the wait route's own use observation, (stamp, seq), private to this
        #: request until the wait is answered and sent; never in the service's shared activity indexes.
        self._private_activity = None

    def __repr__(self):
        return 'Principal(user_id=%r, via=%r, credential_id=%r)' % (
            self.user_id, self.via, self.credential_id)


class ActorNames(dict):
    """Actor label -> display name; a lookup with a non-string key finds nothing."""

    def get(self, key, default=None):
        if not isinstance(key, str):
            return default
        return dict.get(self, key, default)


# ----------------------------------------------------------------------------- store
def _blank_state():
    return {
        'schema_version': SCHEMA_VERSION,
        'cursor_key': secrets.token_hex(32),
        'users': {},
        'usernames': {},
        'sessions': {},
        'credentials': {},
        'credential_tokens': {},
        'reset_tokens': {},
        'projects': {},
        'memberships': {},
        'agents': {},
        # Interview links live under their own key, never under 'invites' (kittrial-5bb.672). The
        # key stays at schema_version 1: an older kit keeps it and never reads it.
        'interview_links': {},
        'audit': [],
        'canonical': {'tasks': {}, 'checkpoints': {}, 'contributions': {}, 'feedback': {}},
    }


#: Sentinel meaning "the record store holds no such result", so a canonical result that
#: legitimately *is* ``None`` is still reported as a hit.
_RESULT_MISSING = object()


_RECORD_STORE_WRITERS = {}
_RECORD_STORE_WRITERS_GUARD = threading.Lock()


def _record_store_writer(path):
    """One in-process lock per record-store file, shared by every RecordStore opened on it (kittrial-5bb.592 r3)."""
    key = os.path.realpath(str(path))
    with _RECORD_STORE_WRITERS_GUARD:
        return _RECORD_STORE_WRITERS.setdefault(key, threading.RLock())


class RecordStore:
    """SQLite sidecar for the service's keyed records with TIME-ONLY retention.

    Revision 7 kept the HTTP idempotency receipts in ``state['idempotency']`` (deleted
    only when the same key was looked up again after its TTL, so it grew without bound)
    and the committed canonical results in ``state['canonical']['results']`` with a
    2048-entry / 2 MiB count+byte eviction. Both made every keyed operation rewrite the
    whole JSON document. Both now live here, in one SQLite table with a ``kind``
    discriminator, in WAL mode:

    * ``get``/``put``/``delete`` are indexed point operations on ``(kind, key)``.
    * ``purge`` removes only records whose own ``expires_at`` has genuinely passed.
      There is deliberately no count or byte eviction: the durable endpoint operation
      journal is what makes a retry safe, so a record is dropped by *age* alone.
    * The store uses the same **trusted clock** as the operation journal
      (``http_authority`` module docstring): ``meta`` holds ``high_water``,
      ``suspect``, ``anchor`` and ``suspect_since``; every write transaction observes
      the raw clock; whether a record has expired is decided against the trusted clock
      (while suspect, the anchor plus the time elapsed since the step, capped at
      ``anchor + max_skew``); ``created_at`` is stamped with the raw clock.
    * **Records expire on the confirmed timeline**, exactly like journal tombstones
      (``aged_from``). The store keeps its OWN trusted-clock state and ``jump_credit``
      in its own ``meta`` table (a mirror of the journal's rules, not shared rows: the
      record store is one file per service, the journal one per project, and each
      observes the same host clock through its own writes). Each row stores
      ``expires_confirmed = expires_at - jump_credit`` (credit at write time); a record
      is expired, and deleted, only when ``expires_confirmed < now - jump_credit``
      (with the clamped trusted clock while suspect), and nothing is deleted by age
      while the store is suspect. An accepted forward jump therefore never ages an
      idempotency record out, so an exact retry of a service-local route (credential
      issue, account/project create, membership changes) replays or is refused, never
      re-executed, while the total uncredited forward clock error stays below 24 h.
    * **Auth expiry is evaluated on a monotone clock**, ``max(raw now, high_water)``
      (:meth:`monotonic_now`). ``high_water`` never decreases and every auth observation
      persists it, so a backward step can never revive an expired session, credential or
      reset value, while a forward step expires one immediately (fail closed, re-issue).
      This is deliberately *not* :meth:`trusted_now`: while suspect that clock is held
      near the anchor so an idempotency record inside its real window can still replay,
      which would keep an expired auth item alive.

      The monotone clock is only one half of an auth expiry. After a forward jump that is
      later corrected, ``high_water`` stays ahead of the raw host clock and any item
      issued in the meantime is stamped on that pinned floor, so its monotone deadline is
      stretched by the jump. An item therefore also carries its raw issuance (and, for an
      idle refresh, raw last-use) stamp, and expires when either its monotone deadline is
      reached OR its real age reaches its lifetime (``Service._expired``). The raw half
      only adds refusals; it never replaces the monotone one.
    """

    def __init__(self, path, clock=time.time, max_skew=JOURNAL_MAX_SKEW_SECONDS,
                 settle=JOURNAL_SUSPECT_SETTLE_SECONDS):
        self.path = Path(path)
        self.clock = clock
        self.max_skew = max_skew
        self.settle = settle
        self._writer = _record_store_writer(self.path)
        self._ensure()

    @contextmanager
    def _connection(self):
        """One SQLite connection, committed and CLOSED when the ``with`` block ends.

        ``sqlite3``'s own context manager commits or rolls back but never closes (P3,
        kittrial-5bb.174): the connection used to go out with the garbage collector, so
        the -wal and -shm files could linger and the database file's time could move at
        an arbitrary moment. ``contextlib.closing`` around it keeps that commit and adds
        the close. Nothing keeps a connection between calls: each ``with`` is its own.
        """
        connection = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA busy_timeout = 30000')
        connection.execute('PRAGMA journal_mode = WAL')
        connection.execute('PRAGMA synchronous = FULL')
        with closing(connection), connection:
            yield connection

    #: Schema of the record store. Schema 2 (revision 11) adds ``expires_confirmed``,
    #: the record's expiry on the confirmed timeline, and its ``(kind,
    #: expires_confirmed)`` index (replacing ``(kind, expires_at)``).
    SCHEMA = 2

    def _ensure(self):
        """Create or upgrade the store in ONE transaction.

        An older store (schema 1: ``expires_at`` only) gains ``expires_confirmed``
        backfilled to ``expires_at`` (no step has been credited: ``jump_credit`` starts
        at 0), the new index replaces the old one, and the schema marker is written, all
        in the same ``BEGIN IMMEDIATE`` transaction, so a crash leaves either the old
        store or the fully upgraded one.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                connection.execute('CREATE TABLE IF NOT EXISTS meta '
                                   '(key TEXT PRIMARY KEY, value)')
                row = connection.execute(
                    "SELECT value FROM meta WHERE key = 'records_schema'").fetchone()
                if row is None or int(float(row[0])) < self.SCHEMA:
                    self._upgrade(connection)
            except BaseException:
                connection.execute('ROLLBACK')
                raise
            connection.execute('COMMIT')

    def _upgrade(self, connection):
        connection.execute(
            'CREATE TABLE IF NOT EXISTS records ('
            'kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT, '
            'created_at REAL NOT NULL, expires_at REAL, expires_confirmed REAL, '
            'PRIMARY KEY (kind, key))')
        columns = {row[1] for row in connection.execute('PRAGMA table_info(records)')}
        if 'expires_confirmed' not in columns:
            connection.execute('ALTER TABLE records ADD COLUMN expires_confirmed REAL')
        connection.execute('UPDATE records SET expires_confirmed = expires_at '
                           'WHERE expires_confirmed IS NULL')
        connection.execute('CREATE INDEX IF NOT EXISTS records_confirmed '
                           'ON records (kind, expires_confirmed)')
        connection.execute('DROP INDEX IF EXISTS records_expiry')
        if connection.execute("SELECT 1 FROM meta WHERE key = 'jump_credit'").fetchone() \
                is None:
            connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES "
                               "('jump_credit', 0.0)")
        connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES "
                           "('records_schema', ?)", (self.SCHEMA,))

    def _now(self):
        return self.clock()

    def _observe(self, connection, now):
        """Advance and persist the trusted-clock state inside a write transaction."""
        state = clock_advance(clock_state(connection), now, self.max_skew, self.settle)
        clock_persist(connection, state)
        return state

    def _view(self, connection, moment):
        return clock_advance(clock_state(connection), moment, self.max_skew, self.settle)

    def trusted_now(self, now=None, connection=None):
        """The trusted clock the next write would see (expiry decisions only)."""
        moment = self._now() if now is None else now
        if connection is None:
            with self._connection() as opened:
                view = self._view(opened, moment)
        else:
            view = self._view(connection, moment)
        return clock_trusted(view, moment, self.max_skew)

    def confirmed_now(self, now=None, connection=None):
        """``trusted_now - jump_credit``: the current time on the confirmed timeline.

        A record has expired only when ``expires_confirmed < confirmed_now``. While the
        store is suspect the trusted clock is held near the anchor *and* the pending
        step is already in the credit, so a record only looks younger (it replays
        rather than being refused) - never older.
        """
        moment = self._now() if now is None else now
        if connection is None:
            with self._connection() as opened:
                view = self._view(opened, moment)
        else:
            view = self._view(connection, moment)
        return clock_trusted(view, moment, self.max_skew) - float(view['jump_credit'] or 0.0)

    def monotonic_now(self, now=None):
        """``max(raw now, persisted high_water)``: the clock auth expiry uses.

        ``high_water`` is the largest raw clock any observation of this store has seen
        and never decreases, so this clock never runs backwards: an item whose expiry was
        compared against it stays expired across a clock correction (or a host that
        booted before NTP), while a forward step still expires one immediately (fail
        closed, re-issue). The observation is persisted, so a rejection that performs no
        other write still records the step and the floor survives a restart.

        This is deliberately NOT :meth:`trusted_now`: while the store is suspect that
        clock is held near the anchor (so an idempotency receipt inside its real window
        can replay), which would keep an expired auth item alive.
        """
        moment = float(self._now() if now is None else now)
        with self._connection() as connection:
            previous = clock_state(connection)
            state = clock_advance(previous, moment, self.max_skew, self.settle)
            if state != previous:
                # kittrial-5bb.592 r3 (clock-writer): the threads of this process take turns here instead of in
                # SQLite's busy handler, which under concurrent readers left some waiting out its 30 s timeout
                # (a 500). Read again after the wait: another thread may already have persisted this moment.
                with self._writer:
                    previous = clock_state(connection)
                    state = clock_advance(previous, moment, self.max_skew, self.settle)
                    if state != previous:
                        connection.execute('BEGIN IMMEDIATE')
                        try:
                            state = self._observe(connection, moment)
                        except BaseException:
                            connection.execute('ROLLBACK')
                            raise
                        connection.execute('COMMIT')
        high = state.get('high_water')
        return moment if high is None else max(moment, float(high))

    def activity_expiry_now(self):
        """Use the durable expiry floor to check a stamp without observing a request."""
        with self._connection() as connection:
            high = clock_state(connection).get('high_water')
        now = self._now()
        return now if high is None else max(now, float(high))

    def get(self, kind, key):
        """The stored record, or ``None``. Never returns an expired record."""
        moment = self._now()
        with self._connection() as connection:
            row = connection.execute(
                'SELECT payload, expires_confirmed FROM records WHERE kind = ? AND key = ?',
                (kind, key)).fetchone()
            confirmed = self.confirmed_now(moment, connection) if row is not None else None
        if row is None:
            return None
        if row['expires_confirmed'] is not None and row['expires_confirmed'] < confirmed:
            self.delete(kind, key)
            return None
        try:
            record = json.loads(row['payload'])
        except (TypeError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def put(self, kind, key, record, ttl=None):
        """Insert or replace one record, honouring ``record['expires_at']`` if given.

        The raw ``expires_at`` is converted to the confirmed timeline with the credit at
        write time (``expires_confirmed = expires_at - jump_credit``). Rewriting an
        existing record with the same ``expires_at`` (commit/unknown of a reservation)
        keeps its original ``expires_confirmed``, so a step credited in between can
        never shorten it.
        """
        moment = self._now()
        expires = record.get('expires_at') if isinstance(record, dict) else None
        if not isinstance(expires, (int, float)):
            expires = moment + float(ttl if ttl is not None else IDEMPOTENCY_TTL_SECONDS)
        expires = float(expires)
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                clock = self._observe(connection, moment)
                credit = float(clock['jump_credit'] or 0.0)
                previous = connection.execute(
                    'SELECT expires_at, expires_confirmed FROM records '
                    'WHERE kind = ? AND key = ?', (kind, key)).fetchone()
                if previous is not None and previous['expires_at'] == expires and \
                        previous['expires_confirmed'] is not None:
                    confirmed = float(previous['expires_confirmed'])
                else:
                    confirmed = expires - credit
                connection.execute(
                    'INSERT OR REPLACE INTO records (kind, key, payload, created_at, '
                    'expires_at, expires_confirmed) VALUES (?, ?, ?, ?, ?, ?)',
                    (kind, key, json.dumps(record, ensure_ascii=False, sort_keys=True),
                     moment, expires, confirmed))
                # Time-only retention is enforced here, on the same transaction, so the
                # table cannot grow without a matching expiry sweep. It is skipped while
                # the clock is suspect and compares the confirmed timeline, so a clock
                # jump can never age a record out early.
                if not clock['suspect']:
                    connection.execute(
                        'DELETE FROM records WHERE kind = ? AND expires_confirmed < ?',
                        (kind, moment - credit))
            except BaseException:
                connection.execute('ROLLBACK')
                raise
            connection.execute('COMMIT')
        return record

    def delete(self, kind, key):
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._observe(connection, self._now())
            connection.execute('DELETE FROM records WHERE kind = ? AND key = ?',
                               (kind, key))
            connection.execute('COMMIT')

    def purge(self, kind=None, now=None):
        """Delete only records past their own expiry on the confirmed timeline.

        A write transaction: it observes the clock and deletes nothing while the store
        is suspect; otherwise it deletes ``expires_confirmed < now - jump_credit``.
        Returns the count.
        """
        moment = self._now() if now is None else now
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            clock = self._observe(connection, moment)
            if clock['suspect']:
                connection.execute('COMMIT')
                return 0
            threshold = moment - float(clock['jump_credit'] or 0.0)
            if kind is None:
                row = connection.execute(
                    'SELECT COUNT(*) FROM records WHERE expires_confirmed < ?',
                    (threshold,)).fetchone()
                connection.execute('DELETE FROM records WHERE expires_confirmed < ?',
                                   (threshold,))
            else:
                row = connection.execute(
                    'SELECT COUNT(*) FROM records WHERE kind = ? AND expires_confirmed < ?',
                    (kind, threshold)).fetchone()
                connection.execute(
                    'DELETE FROM records WHERE kind = ? AND expires_confirmed < ?',
                    (kind, threshold))
            connection.execute('COMMIT')
        return int(row[0])

    def reset_high_water(self, now=None):
        """Operator recovery after a clock correction (never reduces ``jump_credit``)."""
        moment = float(self._now() if now is None else now)
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            credit = clock_state(connection)['jump_credit']
            clock_persist(connection, {'high_water': moment, 'suspect': False,
                                       'anchor': None, 'suspect_since': None,
                                       'jump_credit': credit})
            connection.execute('COMMIT')
        return moment

    def stats(self, now=None):
        """Operator-visible record counts, byte sizes and trusted-clock state."""
        moment = self._now() if now is None else now
        with self._connection() as connection:
            clock = clock_state(connection)
            view = clock_advance(clock, moment, self.max_skew, self.settle)
            trusted = clock_trusted(view, moment, self.max_skew)
            confirmed = trusted - float(view['jump_credit'] or 0.0)
            kinds = {}
            for row in connection.execute(
                    'SELECT kind, COUNT(*) AS total, '
                    'COALESCE(SUM(LENGTH(payload)), 0) AS bytes, '
                    'SUM(CASE WHEN expires_confirmed < ? THEN 1 ELSE 0 END) AS due '
                    'FROM records GROUP BY kind', (confirmed,)):
                kinds[row['kind']] = {'total': int(row['total']),
                                      'bytes': int(row['bytes']),
                                      'expired': int(row['due'] or 0)}
            mode = connection.execute('PRAGMA journal_mode').fetchone()[0]
            total = connection.execute('SELECT COUNT(*) FROM records').fetchone()[0]
        report = {'records': int(total), 'kinds': kinds, 'journal_mode': mode,
                  'trusted_now': trusted, 'confirmed_now': confirmed,
                  'schema': self.SCHEMA,
                  'file_bytes': self.path.stat().st_size if self.path.exists() else 0}
        report.update(clock_report(view))
        report['clock_persisted'] = clock_report(clock)
        return report


class _ActivityExpired(Exception):
    """A staged observation no longer has a live durable source."""


class StateLockBusy(TimeoutError):
    """kittrial-5bb.207 (v4 MUST-4 b): <state>.lock could not be had within the save's wait: another writer holds it.
    A TimeoutError, so every existing handler still sees it; only acquiring the lock raises it, never a write."""


# kittrial-5bb.592 r2 (review item unsaved-wedge, VERIFIED condition 1): what a reconcile may carry from this
# process's unsaved memory onto a newer image another writer committed. An explicit list, never a general merge.
#: A flag whose setting narrows: carried when set to True.
RECONCILE_TRUE_NARROWS = frozenset({'revoked', 'disabled', 'archived', 'used'})
#: kittrial-5bb.607 r4 (Neon): a marker whose setting narrows: carried when set to a non-empty map (mark_suspended's
#: {"at", "reason"}), and never over the marker the newer image already has.
RECONCILE_MARKER_NARROWS = frozenset({'suspended'})
#: A flag whose clearing narrows: carried when set to False.
RECONCILE_FALSE_NARROWS = frozenset({'enabled'})
#: The time and actor of a narrowing just carried, set only where the newer image has none.
RECONCILE_NARROWING_NOTES = frozenset({'revoked_at', 'revoked_by', 'used_at', 'disabled_at', 'disabled_by',
                                       'archived_at', 'archived_by'})
#: A field whose removal would WIDEN (a flag, a deadline): a removal is carried only for other keys.
RECONCILE_KEEP_ON_REMOVAL = RECONCILE_TRUE_NARROWS | RECONCILE_MARKER_NARROWS | RECONCILE_FALSE_NARROWS | frozenset(
    {'expires_at', 'idle_expires', 'absolute_expires', 'expires'})
#: A use stamp: carried only onto a record theirs still has live, and never past its own absolute deadline.
RECONCILE_STAMPS = frozenset({'last_used', 'last_used_raw', 'idle_expires', 'last_seen_at'})
RECONCILE_LISTED = 40


def _reconcile_audit(base_audit, mine_audit):
    """The audit entries this process appended after the image ``base_audit`` came from."""
    if not base_audit:
        return list(mine_audit)
    last = base_audit[-1]
    for index in range(len(mine_audit) - 1, -1, -1):
        if mine_audit[index] == last:
            return list(mine_audit[index + 1:])
    seen = {json.dumps(event, sort_keys=True) for event in base_audit}
    return [event for event in mine_audit if json.dumps(event, sort_keys=True) not in seen]


def _reconcile_time(value):
    """A stored ISO stamp (``now_iso``'s one format) as seconds, or None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return time.mktime(time.strptime(value, '%Y-%m-%dT%H:%M:%SZ')) - time.timezone
    except (ValueError, OverflowError):
        return None


def _reconcile_live(record):
    return isinstance(record, dict) and record.get('revoked') is not True and record.get('disabled') is not True \
        and record.get('enabled') is not False


def reconcile_states(base, mine, theirs, appended=None):
    """Carry this process's unsaved narrowings and audit onto ``theirs``, a newer image. Changes ``theirs``.

    ``base`` is the image this process last loaded or wrote, ``mine`` its memory. Only the kinds on the list
    above are carried: appended audit entries; a narrowing flag; a key removed; a role lowered; an item
    removed from a list; a use stamp on a record that is still live in ``theirs``. Anything else (an added
    session, credential, agent, membership or invite, a raised role, a re-enabled record, a later deadline)
    is dropped. Where both sides changed one value, the narrower one is kept. Returns (carried, dropped),
    the paths of each.

    ``appended`` (r3, audit-multiplicity) is the list of audit events this process appended since ``base``, found
    by the Store by identity, not by value; when None, the older value search is used.
    """
    carried, dropped = [], []
    roles = http_authority.ROLES

    def note(where, path):
        where.append('/'.join(str(part) for part in path))

    def leaf(key, path, old, new, record, have):
        """Carry one changed value into ``record`` (theirs), or say it is dropped."""
        if key in RECONCILE_TRUE_NARROWS and new is True:
            record[key] = True
        elif key in RECONCILE_MARKER_NARROWS and isinstance(new, dict) and new:
            if not record.get(key):
                record[key] = copy.deepcopy(new)
        elif key in RECONCILE_FALSE_NARROWS and new is False:
            record[key] = False
        elif key in RECONCILE_NARROWING_NOTES and old is None and new is not None:
            if record.get(key) is None:
                record[key] = new
        elif len(path) == 3 and path[0] == 'memberships' and old in roles and new in roles \
                and roles.index(new) < roles.index(old) and key in record:
            # A membership theirs removed stays removed: a lowered role never brings it back.
            current = record.get(key)
            if current not in roles or roles.index(new) < roles.index(current):
                record[key] = new
        elif isinstance(old, list) and isinstance(new, list) and isinstance(record.get(key), list) \
                and all(isinstance(item, str) for item in old + new) and set(new) < set(old):
            gone = set(old) - set(new)
            record[key] = [item for item in record[key] if item not in gone]
        elif key in RECONCILE_STAMPS and _reconcile_live(record) and isinstance(new, (int, float, str)):
            # A use stamp never moves a deadline past theirs: a number only ever lowers theirs.
            if isinstance(new, (int, float)):
                if isinstance(record.get('absolute_expires'), (int, float)):
                    new = min(new, record['absolute_expires'])
                if isinstance(record.get(key), (int, float)):
                    new = min(new, record[key])
            else:
                # r3 (Neon S-1, C7): an ISO stamp is compared as a time and only ever moves earlier; a value that is
                # not one is never carried.
                ours, current = _reconcile_time(new), _reconcile_time(record.get(key))
                if ours is None or (record.get(key) is not None and (current is None or current <= ours)):
                    return note(dropped, path)
            record[key] = new
        else:
            return note(dropped, path)
        note(carried, path)

    def walk(old, new, theirs_here, path):
        for key in list(old.keys() | new.keys()):
            here = path + [key]
            if key in old and key not in new:
                # r3 (Neon S-1): a removal is carried only for an entry of a collection (a session, a credential,
                # an invite, a reset token; a membership), never for a field of a record: removing issued_raw,
                # last_used_raw, agent_raw_expires_at, agent_written_raw or must_change_password widens, and so may a
                # field nobody has listed yet.
                entry = len(path) == 1 or (len(path) == 2 and path[0] == 'memberships')
                if key in RECONCILE_KEEP_ON_REMOVAL or not entry:
                    note(dropped, here)
                elif isinstance(theirs_here, dict) and key in theirs_here:
                    del theirs_here[key]
                    note(carried, here)
                continue
            if key not in old:
                if isinstance(theirs_here, dict) and theirs_here is not None and (
                        key in RECONCILE_TRUE_NARROWS | RECONCILE_FALSE_NARROWS | RECONCILE_NARROWING_NOTES
                        | RECONCILE_MARKER_NARROWS) \
                        and len(path) >= 2:
                    leaf(key, here, None, new[key], theirs_here, False)
                else:
                    note(dropped, here)
                continue
            if old[key] == new[key]:
                continue
            if isinstance(old[key], dict) and isinstance(new[key], dict):
                inner = theirs_here.get(key) if isinstance(theirs_here, dict) else None
                if isinstance(inner, dict):
                    walk(old[key], new[key], inner, here)
                # Theirs removed the record: that is already narrower; nothing of ours revives it.
                continue
            if isinstance(theirs_here, dict) and (key in theirs_here or len(path) >= 1):
                leaf(key, here, old[key], new[key], theirs_here, key in theirs_here)
            else:
                note(dropped, here)

    for key in mine.keys() | base.keys():
        if key == 'audit':
            continue
        old, new = base.get(key), mine.get(key)
        if isinstance(old, dict) and isinstance(new, dict) and isinstance(theirs.get(key), dict):
            walk(old, new, theirs[key], [key])
        elif old != new:
            note(dropped, [key])
    if appended is None:
        appended = _reconcile_audit(base.get('audit') or [], mine.get('audit') or [])
    if appended:
        theirs.setdefault('audit', []).extend(appended)
        carried.append('audit (%d)' % len(appended))
    return carried, dropped



def stat_fast_path(platform=None):
    """Whether a path stat and a handle fstat name the same file identity here (kittrial-5bb.592 r3 C2).

    Only on Linux do they read the same inode fields; elsewhere a load proves its generation by reading the file.
    A function of the platform name, so the rule is tested without building a Store under a pretended platform.
    """
    return (sys.platform if platform is None else platform).startswith('linux')

class Store:
    """Atomic JSON persistence and the cross-process authority snapshot."""

    GENERATION_WAIT = 5.0

    def __init__(self, path, clock=time.time, *, migrate=True):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.RLock()
        #: Since when the state in memory holds something the file does not, on this store's
        #: clock: a save could not have the state lock. None when the file is current.
        self.unsaved_since = None
        self._stat_fast_path = stat_fast_path()
        self._generation = None
        self._state_pin = None
        #: Bumped each time this store writes or adopts a state image (_pin_generation): a cheap 'has the authority
        #: state changed since' for one request (kittrial-5bb.592 r7, the agents page's final check).
        self.revision = 0
        self._refreshing_generation = False
        self._fold_activity = None
        self._activity_write = None
        #: kittrial-5bb.592 r2: the bytes of the image this store last loaded or wrote, the base a reconcile
        #: diffs this process's unsaved memory against.
        self._durable = None
        #: kittrial-5bb.592 r3 (audit-multiplicity): the audit event objects of the image this store last loaded or
        #: wrote. Held, so no object id is reused; an event in memory that is not among them is this process's own.
        self._audit_known = []
        #: kittrial-5bb.607 r2: the writer-record entry of the file this store last loaded and trusted, or wrote;
        #: None after a load it did not trust (a suspending load never carries the foreign entry forward).
        self._trusted_entry = None
        #: The fenced credentials a load just suspended, to be saved at once (VERIFIED condition 6).
        self._suspended_unsaved = []
        #: r4 (zcrev S1): the entry a load trusted out of a two-entry (pending) record, to be confirmed alone.
        self._confirm_pending = None
        self.state = self._load()
        if self.state['cursor_key'] is None:
            self.state['cursor_key'] = secrets.token_hex(32)
            if migrate:
                self.save()
        if migrate:
            # kittrial-5bb.607 r5 (merge onto 1207a): a Store opened with migrate=False (admin's dry-run extension,
            # "Nothing was changed") writes nothing, so a load's suspension and the pair's confirmation wait for the
            # next writing Store; the suspension still holds in memory, so it fails closed.
            self._save_suspension()
            self._confirm_trusted()
        self.records = RecordStore(
            self.path.with_name(self.path.name + RECORD_STORE_SUFFIX),
            clock=lambda: self.clock())
        if migrate:
            self._migrate_records()

    def now(self):
        return self.clock()

    @staticmethod
    def _identity(info):
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('The service state must be a regular file')
        # kittrial-5bb.592 r2 (Opus NOTE 1): st_ctime_ns too, so an in-place overwrite that puts the mtime back
        # is still a new generation (any write to the inode moves its ctime).
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)

    def _path_identity(self):
        """The identity of the file at the path now. On the fast path (Linux) a stat; on the slow path an open and an
        fstat, so it is compared with the read handle's fstat from the same call (r3, windows-ci: from Python 3.12 a
        Windows path stat and a handle fstat disagree in st_ctime)."""
        try:
            if self._stat_fast_path:
                return self._identity(self.path.stat())
            handle = open_regular(Path(os.path.realpath(str(self.path))))
            try:
                return self._identity(os.fstat(handle.fileno()))
            finally:
                handle.close()
        except FileNotFoundError:
            return None

    def _read_image(self):
        try:
            handle = open_regular(Path(os.path.realpath(str(self.path))))
        except FileNotFoundError:
            if self._path_identity() is not None:
                raise ValueError('The service state changed while opening') from None
            return None, None, None, None
        try:
            info = os.fstat(handle.fileno())
            identity = self._identity(info)
            raw = handle.read()
            if identity != self._path_identity() or len(raw) != identity[-1]:
                raise ValueError('The service state changed while reading')
            # kittrial-5bb.607 r2: the file's bytes and identity, from the descriptor the bytes were read from.
            entry = writer_entry(raw, info)
            if self._stat_fast_path:
                pin, handle = handle, None
                return identity, raw, pin, entry
            return hashlib.sha256(raw).digest(), raw, None, entry
        finally:
            if handle is not None:
                handle.close()

    @staticmethod
    def _close_pin(handle):
        try:
            handle.close()
        except OSError:
            pass

    def _hold_pin(self, handle):
        # The open handle prevents reuse of the inode of our cached Linux image.
        return weakref.finalize(self, self._close_pin, handle) if handle is not None else None

    def _pin_generation(self, generation, pin):
        old_pin = self._state_pin
        self._state_pin, self._generation = pin, generation
        self.revision += 1
        if old_pin is not None:
            old_pin()

    @staticmethod
    def _parse(raw):
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict) or data.get('schema_version') != SCHEMA_VERSION:
            raise ValueError('Unsupported or corrupt service store schema')
        cursor_key = data.get('cursor_key')
        for key, default in _blank_state().items():
            value = data.setdefault(key, default)
            if isinstance(default, (dict, list)) and not isinstance(value, type(default)):
                raise ValueError('Corrupt service store field: ' + key)
        if not isinstance(cursor_key, str) or len(cursor_key) < 32:
            data['cursor_key'] = None
        # kittrial-5bb.607: one set of credentials in memory; the writer-record check is r2's (load_state_document).
        merge_fenced(data)
        return data

    def _load(self, image=None):
        generation, raw, pin, entry = self._read_image() if image is None else image
        if raw is None:
            # r3 (first-publication): a known, empty base, so a later reconcile onto the first file is possible.
            self._durable = b''
            self._audit_known = []
            self._trusted_entry = None
            return _blank_state()
        try:
            data = self._parse(raw)
            held = self._hold_pin(pin)
        except BaseException:
            if pin is not None:
                self._close_pin(pin)
            raise
        self._pin_generation(generation, held)
        self._durable = raw
        self._audit_known = list(data['audit'])
        self._check_writer(data, entry)
        return data

    def _check_writer(self, data, entry):
        """kittrial-5bb.607 r2: trust the loaded file only when the writer record names its bytes AND identity.

        Otherwise every live fenced credential is suspended, with one ``credential.suspend`` audit event, and the
        store saves it at once (:meth:`_save_suspension`), so the suspension and its audit are durable. A load
        that suspends trusts nothing, so its own save records only its own new file, never the foreign one.
        """
        trusted = writer_trusted_entry(self.path, entry)
        fenced = {key for key, record in data['credentials'].items() if is_fenced(record)}
        self._trusted_entry = trusted
        # r4 (zcrev S1): a stop between a replace and its confirm leaves [old, new], and a later load would trust
        # either; the one this load trusted is confirmed alone once the load is done (_confirm_trusted).
        self._confirm_pending = trusted if trusted is not None and len(read_writer_record(self.path) or ()) > 1 \
            else None
        if not fenced or trusted is not None:
            return []
        marked = mark_suspended(data['credentials'], fenced, now_iso(self.clock()))
        if marked:
            data['audit'].append({
                'time': now_iso(self.clock()), 'request_id': None, 'user_id': None, 'actor': None,
                'credential_id': None, 'project_id': None, 'action': 'credential.suspend', 'outcome': 'committed',
                'reason': ('%d fenced: %s; %s' % (len(marked), ', '.join(marked[:10]) + (' ...' if len(marked) > 10
                                                                                       else ''),
                                                    'the state file was written or restored by another kit'))[:200]})
            self._suspended_unsaved = marked
            try:
                print('The service state was written or restored by another kit: %d fenced credential(s) are '
                      'suspended until an operator confirms or revokes them (admin.py fenced-credentials).'
                      % len(marked), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        return marked

    def _confirm_trusted(self):
        """r4 (zcrev S1): name the file a load trusted out of a pending pair alone, so the other entry (a file a
        stop left behind, or one moved back) is never trusted again. Under the exclusive lock, and only while the
        file is still that entry and the record still the pair; never raises (a pair left as it was is r3's state).
        A read-only loader (load_state_document) does not come here and writes nothing."""
        trusted, self._confirm_pending = self._confirm_pending, None
        if trusted is None:
            return
        try:
            with file_lock(str(self.path) + '.lock', timeout=self.GENERATION_WAIT):
                entries = read_writer_record(self.path) or []
                if len(entries) < 2 or trusted not in entries:
                    return
                handle = open_regular(Path(os.path.realpath(str(self.path))))
                try:
                    current = writer_entry(handle.read(), os.fstat(handle.fileno()))
                finally:
                    handle.close()
                if not writer_entries_match(current, trusted):
                    return
                write_writer_record(self.path, [trusted])
        except Exception as error:                  # (TimeoutError, OSError, ValueError): the pair stays
            try:
                print('The writer record of %s was not confirmed after a load (%s); the pair stays.'
                      % (ascii(str(self.path)), ascii(str(error)[:200])), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def _save_suspension(self):
        """Save a suspension a load just made (condition 6). A save that cannot run now leaves it in memory, unsaved,
        and refused all the same; the next save writes it."""
        if not self._suspended_unsaved:
            return
        try:
            self.save()
        except (TimeoutError, OSError) as error:
            try:
                print('busy: the suspension was not saved yet (%s); it holds in memory.' % ascii(str(error)[:200]),
                      file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
            return
        self._suspended_unsaved = []

    def _read_unlocked(self):
        """One bounded read without <state>.lock, where the fast path is off (Windows, macOS).

        The handle is open for this one read only, so a writer's os.replace waits at most that long
        (Store._replace retries a Windows sharing violation). Every kit writer replaces the file atomically, so
        a read sees one whole image; a replace during the read is seen by the identity check and read again.
        """
        for attempt in range(3):
            try:
                return self._read_image()
            except ValueError:
                if attempt == 2:
                    raise
        raise ValueError('The service state could not be read')

    def _adopt(self, image):
        if image[0] is None:
            raise busy()
        self._refreshing_generation = True
        try:
            self.state = self._load(image)
        finally:
            self._refreshing_generation = False

    def _warm_generation(self):
        if self._stat_fast_path and not self._refreshing_generation:
            try:
                return self._path_identity() == self._generation
            except (OSError, ValueError):
                pass
        return False

    def refresh_authority(self, *, reload=False, wait=None):
        """Prove current state. Only a request boundary can replace the live view.

        A stable Linux identity needs a stat alone. Changed images and all
        Windows reads use the same file fence as the canonical endpoint. A
        nested recheck may hold references into a staged mutation, so it can
        refuse a changed image but cannot substitute a new state dictionary.
        """
        if not reload and self._warm_generation():
            return
        timeout = self.GENERATION_WAIT if wait is None else wait
        with self.lock:
            if self._warm_generation():
                return
            try:
                self._refresh_locked(reload, timeout)
            except (OSError, ValueError, RecursionError):
                raise busy() from None
            finally:
                # kittrial-5bb.607 r2 (condition 6): a reload that suspended saves it at once, after the shared
                # file lock above is released. kittrial-5bb.207 r2 (R7): only a reload, the request boundary,
                # retries it; a nested read-only refresh (a wait's decision phase) keeps it effective in memory.
                if reload and self._suspended_unsaved:
                    self._save_suspension()
                self._confirm_trusted()

    def _refresh_locked(self, reload, timeout):
        """The body of :meth:`refresh_authority`, under ``self.lock``."""
        if self._stat_fast_path:
            with file_lock(str(self.path) + '.lock', timeout=timeout, shared=True):
                current = self._path_identity()
                if current == self._generation:
                    return
                if current is None or not reload:
                    raise busy()
                if self.unsaved_since is None:
                    self._adopt(self._read_image())
                    return
        else:
            # kittrial-5bb.592 r2 (windows-read-lock): msvcrt has no shared lock, so a read here takes
            # none and relies on the atomic replace instead, as the Linux fast path does.
            image = self._read_unlocked()
            if image[0] == self._generation:
                return
            if image[0] is None or not reload:
                raise busy()
            if self.unsaved_since is None:
                self._adopt(image)
                return
        # A newer image, and memory holds what the file does not: reconcile, never refuse for good.
        self._reconcile(timeout)

    def _reconcile(self, timeout):
        """Carry this process's unsaved narrowings and audit onto the newer image, and write it (r2, unsaved-wedge).

        Under the exclusive <state>.lock. What is carried is the explicit list of :func:`reconcile_states`;
        everything else this process held is dropped, said in one ``state.reconcile`` audit event and on
        stderr. A lock timeout or a failed write answers busy for this request only, and leaves memory as it
        was, so the next request boundary tries again.
        """
        with file_lock(str(self.path) + '.lock', timeout=timeout):
            generation, raw, pin, entry = self._read_image()
            if pin is not None:
                self._close_pin(pin)
            if generation is None or self._durable is None:
                raise busy()
            if generation == self._generation:
                self._write()
                return
            theirs = self._parse(raw)
            mine = self.state
            trusted_before = self._trusted_entry
            suspended_before = list(self._suspended_unsaved)   # r4 (Neon SHOULD-1): restored with the rest
            # kittrial-5bb.607 r2: another kit's file is checked here too; a suspension rides on this write.
            self._check_writer(theirs, entry)
            base = self._parse(self._durable) if self._durable else _blank_state()
            known = {id(event) for event in self._audit_known}
            appended = [event for event in mine.get('audit') or [] if id(event) not in known]
            carried, dropped = reconcile_states(base, mine, theirs, appended=appended)
            listed = dropped[:RECONCILE_LISTED] + (['...'] if len(dropped) > RECONCILE_LISTED else [])
            reason = 'dropped %d: %s; carried %d' % (len(dropped), ', '.join(listed) or '-', len(carried))
            theirs['audit'].append({
                'time': now_iso(self.clock()), 'request_id': None, 'user_id': None, 'actor': None,
                'credential_id': None, 'project_id': None, 'action': 'state.reconcile', 'outcome': 'committed',
                'reason': reason[:200]})
            self.state = theirs
            try:
                self._write()
            except BaseException:
                self.state = mine
                self._trusted_entry = trusted_before
                self._suspended_unsaved = suspended_before
                raise
            self._suspended_unsaved = []
            try:
                print('Another writer changed the service state while this process held unsaved changes; '
                      'they were reconciled onto it: %s' % ascii(reason[:2000]), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def _require_write_generation(self):
        try:
            current = self._path_identity() if self._stat_fast_path else self._read_image()[0]
        except (OSError, ValueError):
            raise TimeoutError('The service state generation could not be proved') from None
        if current != self._generation:
            raise TimeoutError('The service state was superseded by another writer')

    def _migrate_records(self):
        """Move a pre-revision-8 ``idempotency``/``results`` document into the store.

        A state document written by revision 7 or earlier still carries both maps. They
        are imported once into the record store (honouring each recorded ``expires_at``)
        and then removed from the JSON document, so a restart keeps every live receipt
        without ever rewriting the document again.
        """
        moved = False
        legacy_idempotency = self.state.pop('idempotency', None)
        if isinstance(legacy_idempotency, dict) and legacy_idempotency:
            for digest, record in legacy_idempotency.items():
                if isinstance(digest, str) and isinstance(record, dict):
                    self.records.put('idempotency', digest, record,
                                     ttl=IDEMPOTENCY_TTL_SECONDS)
            moved = True
        canonical = self.state.get('canonical')
        if isinstance(canonical, dict):
            legacy_results = canonical.pop('results', None)
            if isinstance(legacy_results, dict) and legacy_results:
                for key, value in legacy_results.items():
                    if isinstance(key, str):
                        self.records.put('result', key, {'result': value},
                                         ttl=RESULT_RETENTION_SECONDS)
                moved = True
        if moved:
            self.save()

    #: How long :meth:`save_soon` waits for the state lock the first time (kittrial-5bb.156).
    #: A try-lock (kittrial-5bb.596): an optional stamp must not hold ``Store.lock`` behind the
    #: cross-process file lock while every request's authenticate waits for it.
    SOON_WAIT = 0.0

    def save_soon(self, what='a last-use stamp'):
        """Save, without making the caller wait a minute for it. Returns whether it was saved.

        For state changes a request's answer can do without, such as a refusal's audit
        entry. The first timeout keeps the change in memory, and subsequent calls try
        without waiting until it is saved. The canonical backend preserves its existing
        pre-effect fence when durable state is still outstanding. Authentication use
        observations have their own in-memory storage and do not set this unsaved mark.
        """
        with self.lock:
            first = self.unsaved_since is None
            try:
                self.save(wait=self.SOON_WAIT if first else 0.0)
                return True
            except TimeoutError as waited:
                if first:
                    print('busy: %s was not saved, the state lock could not be had; it is kept in memory and '
                          'written with the next save: %s' % (what, ascii(str(waited)[:400])),
                          file=sys.stderr, flush=True)
                return False

    @contextmanager
    def _state_file_lock(self, wait):
        """<state>.lock for one save; a timeout ACQUIRING it is StateLockBusy (a write's own TimeoutError is not)."""
        try:
            lock = file_lock(str(self.path) + '.lock', timeout=wait)
            lock.__enter__()
        except TimeoutError as busy:
            raise StateLockBusy(str(busy)) from None
        try:
            yield
        except BaseException:
            if not lock.__exit__(*sys.exc_info()):
                raise
        else:
            lock.__exit__(None, None, None)

    def save(self, wait=60.0, *, activity_only=False, force_activity=False):
        # kittrial-5bb.592 r8 (codexrev 1): every save ATTEMPT of authority state moves the revision, saved or not: a
        # narrowing that stays in memory after a failed save is still a change a page built before it must not show.
        if not activity_only:
            self.revision += 1
        # One unique temporary per write, then an atomic replace. A fixed
        # ``<name>.tmp`` would let a second writer (or a stale process) clobber an
        # in-flight snapshot before it is renamed, so the name carries the pid and a
        # random suffix. The lock is re-entrant, so callers that already hold it
        # (the whole mutation boundary) still get a consistent snapshot.
        #
        # ``<state>.lock`` is a *cross-process* lock: the canonical endpoint takes the
        # same file around live-authority re-validation plus its effect, so an
        # authority change persisted here (revocation, membership, disable) is either
        # committed before the endpoint's check or serialized after the effect.
        with self.lock:
            written = False
            try:
                with self._state_file_lock(wait):
                    self._require_write_generation()
                    fold_activity = self._fold_activity() if self._fold_activity is not None else None
                    stamps = fold_activity(force=force_activity) if fold_activity is not None else nullcontext(None)
                    try:
                        with stamps as staged:
                            if staged is not None or not activity_only:
                                self._activity_write = staged
                                try:
                                    self._write()
                                    written = True
                                finally:
                                    self._activity_write = None
                    except _ActivityExpired:
                        if not activity_only:
                            self._write()
                            written = True
            except TimeoutError:
                if written:
                    return
                # Whatever this save was to write is in memory only, until a save succeeds.
                if self.unsaved_since is None:
                    self.unsaved_since = self.clock()
                raise
            except Exception:
                # Once the atomic replace is done the file holds this state, so the save has
                # succeeded, whatever releasing the lock afterwards raises. A caller that took a
                # widening back on this exception would leave memory narrower than the file, and
                # the grant the owner saw fail would return at the next restart (review of
                # kittrial-5bb.487 F2). So a save raises only BEFORE the replace.
                if written:
                    return
                raise

    #: How long a Windows sharing violation on the replace is retried (a reader holding the file for one read).
    REPLACE_WAIT = 2.0

    def _replace(self, temporary):
        """os.replace; on Windows a reader's open handle is a sharing violation, retried in bounded time (r2).

        A replace still refused then raises TimeoutError, so :meth:`save` keeps the change in memory as unsaved
        (busy), never a lost write.
        """
        deadline = time.monotonic() + self.REPLACE_WAIT
        while True:
            try:
                os.replace(temporary, self.path)
                return
            except PermissionError:
                if os.name != 'nt':
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError('The service state file stayed open in a reader; it was not replaced') \
                        from None
                time.sleep(0.01)

    def _write(self):
        """Write the whole state to the file. The caller holds both locks."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            '%s.%d.%s.tmp' % (self.path.name, os.getpid(), secrets.token_hex(4)))
        # Credential rollback holds the old audit prefix until saving succeeds.
        # Serialize its bounded tail without dropping that rollback evidence in memory.
        activity = self._activity_write
        state = self.state if activity is None else activity.state
        if len(state['audit']) > AUDIT_LIMIT:
            state = dict(state, audit=state['audit'][-AUDIT_LIMIT:])
        # kittrial-5bb.607: fenced credentials go under their own keys. While there are any, the writer record names
        # the file this store trusted and the new one before the replace, and the new one alone after it (r2): the
        # bytes are hashed exactly as written, and each identity is stat'ed after its handle is closed.
        state, fenced = split_fenced(state)
        data = (json.dumps(state, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        pin = held = None
        pending = None
        try:
            with open(temporary, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if fenced:
                pending = settled_entry(temporary, data)
                trusted = self._trusted_entry
                write_writer_record(self.path, [trusted, pending] if trusted and trusted != pending else [pending])
            pinned = None
            if self._stat_fast_path:
                pin = open_regular(temporary)
                generation = self._identity(os.fstat(pin.fileno()))
                held = self._hold_pin(pin)
                pinned, pin = pin, None
            else:
                generation = hashlib.sha256(data).digest()
            if activity is not None:
                activity.check()
            self._replace(temporary)
        except BaseException:
            if pin is not None:
                self._close_pin(pin)
            if held is not None:
                held()
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        if pinned is not None:
            # The rename moves the inode's ctime: take the identity again, from the pin (r2, ctime).
            try:
                generation = self._identity(os.fstat(pinned.fileno()))
            except (OSError, ValueError):
                pass
        self._pin_generation(generation, held)
        self._durable = data
        self._audit_known = list(self.state['audit'])
        # The record names the replaced file alone (confirm_writer_record never raises).
        self._trusted_entry = confirm_writer_record(self.path, data, pending) if fenced else None
        # Saved. Nothing after the replace may raise (review of kittrial-5bb.487 F2): a log stream
        # that is closed or broken must not turn a written state into a failed save.
        if self.unsaved_since is not None:
            self.unsaved_since = None
            try:
                print('The state is saved again; what was kept in memory is written.', file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass


# --------------------------------------------------------------------------- service
AGENT_ROLES = ('worker', 'reviewer')


def validate_claim_limit(value):
    """The stored form of one owner-supplied per-agent claim limit.

    ``None`` clears the setting back to the default; a whole number inside the
    editable bounds is kept. Anything else names what was wrong, so the route can
    answer 422 with the field and the bounds instead of storing a value that would
    silently mean something else.
    """
    try:
        return claim_limit.validate_limit(value)
    except ValueError as error:
        raise invalid(str(error)) from None


def validate_agent_role(value):
    """The stored form of an agent's role ('worker' or 'reviewer', or None to clear)."""
    if value is None:
        return None
    if isinstance(value, str):
        clean = value.strip()
        if clean in AGENT_ROLES:
            return clean
    raise invalid("role must be 'worker' or 'reviewer'")


def validate_agent_credential_days(value):
    """The installation's agent-only lifetime; changing it rewrites no credential."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= AGENT_CREDENTIAL_DAYS_MAX:
        raise ValueError('agent_credential_days must be a whole number from 1 to 366')
    return value


def validate_agent_credential_profile(value):
    if not isinstance(value, str) or value not in AGENT_CREDENTIAL_PROFILES:
        raise ValueError('agent_credential_profile must be home or office')
    return value


def _validate_agent_credential_policy(policy):
    validate_agent_credential_profile(policy['profile'])
    days = validate_agent_credential_days(policy['agent_credential_days'])
    warning = policy['agent_credential_warning_days']
    urgent = policy['agent_credential_urgent_days']
    if type(warning) is not int or not 0 <= warning <= days:
        raise ValueError('agent_credential_warning_days must be zero or a whole number up to the lifetime')
    if type(urgent) is not int or urgent < 0 or (urgent and urgent >= warning):
        raise ValueError('agent_credential_urgent_days must be zero or a whole number below the warning threshold')
    for field in ('agent_credential_extend_all', 'revoke_agent_credentials_on_account_change'):
        if type(policy[field]) is not bool:
            raise ValueError('%s must be a boolean' % field)


def _default_agent_warning_days(days):
    warning = min(AGENT_CREDENTIAL_WARNING_DAYS_DEFAULT, days)
    urgent = min(AGENT_CREDENTIAL_URGENT_DAYS_DEFAULT, max(0, warning - 1))
    return warning, urgent


def stored_agent_credential_policy(state):
    """Read a versioned policy without applying launch or profile defaults."""
    if 'agent_credential_policy' not in state:
        return None
    policy = state['agent_credential_policy']
    fields = {'schema_version', 'profile', 'saved_from'} | set(AGENT_CREDENTIAL_POLICY_FIELDS)
    if (not isinstance(policy, dict) or set(policy) != fields or type(policy['schema_version']) is not int
            or policy['schema_version'] != 1 or policy['saved_from'] not in ('profile', 'legacy-launch')):
        raise ValueError('Stored agent credential policy is unreadable')
    _validate_agent_credential_policy(policy)
    return policy


def session_limit_refusal(idle_minutes=None, absolute_hours=None):
    """The one sentence a refused session limit is refused with, naming what was given."""
    return SESSION_LIMIT_SENTENCE % (SESSION_IDLE_MIN_MINUTES, SESSION_IDLE_MAX_MINUTES,
                                     SESSION_ABSOLUTE_MIN_HOURS, SESSION_ABSOLUTE_MAX_HOURS,
                                     idle_minutes, absolute_hours)


def session_limit_seconds(idle_minutes=None, absolute_hours=None):
    """The installation's session idle and absolute limits, in seconds (kittrial-5bb.330).

    The surface of a setting is whole minutes for the idle window and whole hours for the
    absolute limit; the ``Service`` keeps and compares them in seconds, which is what this
    returns as ``(session_idle, session_absolute)``. ``None`` means the installation did not
    set that limit, so the reviewed default applies unchanged.

    A value outside its bounds, a value that is not a whole number, and an absolute limit
    shorter than the idle window are all refused with the same one sentence
    (:func:`session_limit_refusal`). Nothing is clamped: a caller that reads a setting
    refuses it, and no state is opened or written before that refusal. Changing the limits
    never rewrites a live session; a session issued before the change keeps the deadlines it
    was stamped with, and the next log-in carries the new ones.
    """
    for value, low, high in ((idle_minutes, SESSION_IDLE_MIN_MINUTES, SESSION_IDLE_MAX_MINUTES),
                             (absolute_hours, SESSION_ABSOLUTE_MIN_HOURS, SESSION_ABSOLUTE_MAX_HOURS)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or not low <= value <= high):
            raise ValueError(session_limit_refusal(idle_minutes, absolute_hours))
    session_idle = SESSION_IDLE_SECONDS if idle_minutes is None else idle_minutes * 60
    session_absolute = SESSION_ABSOLUTE_SECONDS if absolute_hours is None else absolute_hours * 3600
    if session_absolute < session_idle:
        raise ValueError(session_limit_refusal(idle_minutes, absolute_hours))
    return session_idle, session_absolute


#: Marks an entry that did not exist before a mutation wrote it (kittrial-5bb.487).
_ABSENT = object()

# r3 (codexrev MUST 1): ``seen`` is the session's stored last_used_raw when the use was observed, so a fold can tell
# that the stored value was lowered after it (a later observation corrected a backward step).
_Activity = namedtuple('_Activity', 'via key digest user_id agent_id created moment raw seen', defaults=(None,))
#: kittrial-5bb.207 addendum 2 (v4-v6, B1): an ACCEPTED wait observation: its stamp, the binding (the exact scope of the
#: authority that answered the wait) and the observation's sequence number, a deterministic tie-break only.
_Accepted = namedtuple('_Accepted', 'stamp binding seq')
#: The most note destinations a wait reads (kittrial-5bb.447's cap; kittrial-5bb.207 makes it part of the scope).
NOTE_PROJECTS_MAX = 50


def _iso_epoch(value):
    """Seconds since the epoch of a ``now_iso`` text, or None when it is not one."""
    try:
        return calendar.timegm(time.strptime(value, '%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError, ValueError):
        return None
_ActivityWrite = namedtuple('_ActivityWrite', 'state check')


class _Widening:
    """What one authority-WIDENING mutation wrote, so a failed save can take it back (kittrial-5bb.487).

    ``Store.save`` raises only before its atomic replace (the state lock timed out, or the
    temporary could not be written or renamed; what follows the replace cannot fail it), so
    when it raises nothing of this change is on disk. Leaving the change in memory made it durable with the next unrelated save, with
    no audit entry, and in force at once: a coordinator grant whose save failed authorised
    approvals (Fable audit .482 F1). The rule is the one ``create_project`` already follows
    (kittrial-5bb.255) and docs/HTTP_MUTATION_PERSISTENCE.md states: a failed save takes a
    widening back out of memory. A NARROWING keeps its effect instead (see
    :meth:`Service._save_narrowing`): undoing a failed revocation would hand back what the
    owner was taking away.

    Entries are restored exactly, each to the value it had when :meth:`remember` first saw it.
    The caller holds ``store.lock`` from before the first write to the end, so the prior values
    include any narrowing another request kept in memory unsaved, and that narrowing survives
    the undo. Audit events this mutation appended are removed too, except refusals.
    """

    def __init__(self, service):
        self.service = service
        self.entries = []
        self.audit_start = len(service.state['audit'])
        # A lock wait that ran out marks the state unsaved; once this change is undone memory is
        # what it was, so the mark it set is taken back too (review of .487 F5), unless the
        # change also kept a narrowing.
        self.unsaved_before = service.store.unsaved_since
        self.kept = False
        self.saved = False

    def remember(self, container, key):
        """Record ``container[key]`` (or its absence) before the mutation writes it; returns ``container``."""
        if not self.saved and not any(c is container and k == key for c, k, _ in self.entries):
            self.entries.append((container, key, copy.deepcopy(container[key]) if key in container else _ABSENT))
        return container

    def created(self, container, key):
        """Record that ``container[key]`` was absent before this mutation added it."""
        if not self.saved:
            self.entries.append((container, key, _ABSENT))
        return container

    def save(self, keeps_narrowing=False):
        """Save; with ``keeps_narrowing`` a failure marks what this mutation also narrowed as kept."""
        try:
            self.service.store.save()
        except Exception as error:
            if keeps_narrowing:
                self.kept = True
                try:
                    error.kept_narrowing = True
                except AttributeError:
                    pass
                if self.service.store.unsaved_since is None:
                    self.service.store.unsaved_since = self.service.store.clock()
            raise
        self.saved = True

    def undo(self):
        for container, key, prior in reversed(self.entries):
            if prior is _ABSENT:
                container.pop(key, None)
            else:
                container[key] = prior
        audit = self.service.state['audit']
        refusals = [event for event in audit[self.audit_start:] if event.get('outcome') in ('denied', 'rejected')]
        del audit[self.audit_start:]
        audit.extend(refusals)
        if not self.kept and not refusals:
            self.service.store.unsaved_since = self.unsaved_before


class Service:
    """The authenticated authorization boundary.

    Callers must invoke a public method with a :class:`Principal` obtained from
    :meth:`authenticate`. Every project-scoped method re-reads current membership;
    no client-supplied role or actor label is trusted.
    """

    ACTIVITY_CADENCE = 60.0
    ACTIVITY_LIMIT = 4096
    ACTIVITY_STOP_SECONDS = 2.0

    def __init__(self, store, *, session_idle=SESSION_IDLE_SECONDS,
                 session_absolute=SESSION_ABSOLUTE_SECONDS,
                 credential_ttl=CREDENTIAL_TTL_SECONDS, reset_ttl=RESET_TTL_SECONDS,
                 idempotency_ttl=IDEMPOTENCY_TTL_SECONDS,
                 result_retention=RESULT_RETENTION_SECONDS,
                 login_max_attempts=LOGIN_MAX_ATTEMPTS, public_url=None, public_origin=None,
                 interview_session_idle=None, interview_session_absolute=None,
                 lookup_max=LOOKUP_MAX_PER_WINDOW, lookup_window=LOOKUP_WINDOW_SECONDS,
                 approval_by_another_party=False, agent_credential_days=_AGENT_LIFETIME_DEFAULT,
                 agent_credential_profile='office',
                 password_min_length=DEFAULT_PASSWORD_MIN, desktop_wakes_enabled=False, inbox_wakes_enabled=False):
        self.store = store
        self._pending_activity = OrderedDict()
        self._agent_activity = {}
        self._activity_closed = False
        # kittrial-5bb.207 addendum 2: accepted wait observations, per credential key a list of per-binding candidates.
        # _accepted_lock is a LEAF: never held while taking store.lock, doing I/O or calling out. Lock order is always
        # store.lock -> _accepted_lock.
        self._accepted_activity = {}
        self._accepted_lock = threading.Lock()
        self._activity_seq = itertools.count(1)
        self.activity_counters = Counter()
        self._activity_logged_at = {}
        store._fold_activity = weakref.WeakMethod(self._persist_activity)
        # Built by the paged roster, then kept current for pages doing native reads
        # outside the store lock. Only candidate IDs are shared, never decisions.
        self._page_worker_credential_ids = None
        #: Per-agent locks spanning the claim gate's held-set read and the claim write
        #: (kittrial-5bb.276 revision; per-agent in kittrial-5bb.300). Keyed by the
        #: agent id so concurrent claims by one agent serialize while unrelated agents'
        #: claims do not wait for each other. One service process is the supported setup.
        self._claim_gates_guard = threading.Lock()
        self._claim_gates = {}
        #: The installation's setting "nobody approves work of their own party" (slice 1a of
        #: docs/WEB_COORDINATOR_DESIGN.md, kittrial-5bb.199). OFF unless the operator turns it
        #: on: with it off every review rule is exactly what it was.
        self.approval_by_another_party = approval_by_another_party is True
        self.desktop_wakes_enabled = desktop_wakes_enabled is True
        self.inbox_wakes_enabled = inbox_wakes_enabled is True
        self._idle_wake_feeds = {}
        self._wake_pass_locks = {}
        self.session_idle = session_idle
        self.session_absolute = session_absolute
        #: The installation's password minimum (kittrial-5bb.363), default 5 (kittrial-5bb.547). Every
        #: writer goes through hash_password/redeem_reset with this value, so the rule
        #: cannot drift between the bootstrap prompt and the web forms.
        self.password_min_length = validate_password_min_length(password_min_length)
        self.credential_ttl = credential_ttl
        self.agent_credential_profile = validate_agent_credential_profile(agent_credential_profile)
        self._launch_agent_credential_ttl = (None if agent_credential_days is _AGENT_LIFETIME_DEFAULT
                                             else validate_agent_credential_days(agent_credential_days) * 86400)
        stored_agent_credential_policy(self.state)
        self._warning_lock = threading.Lock()
        self._warnings_failed = False
        self.reset_ttl = reset_ttl
        self.idempotency_ttl = idempotency_ttl
        self.result_retention = result_retention
        self.login_max_attempts = login_max_attempts
        #: Canonical base URL of this service, used only to render the copyable agent
        #: setup/resume snippets. It is deployment configuration, never request data.
        # kittrial-5bb.360: the address goes into the set-up commands people paste into a shell.
        if public_url:
            from server_address import public_url_problem
            problem = public_url_problem(public_url, 'the service start (--public-url)')
            if problem:
                raise ValueError(problem)
        self.public_url = (public_url or '').rstrip('/') or None
        #: The origin a browser sends for this site (kittrial-5bb.672): an interview link's bind
        #: compares the request's Origin header with it, never with its Host. Deployment
        #: configuration like public_url, https only, kept in the one form both sides of that
        #: comparison take (server_address.origin_form); None until the operator sets it, and
        #: then no link binds (the view and the bind say so).
        if public_origin:
            from server_address import origin_form, public_origin_problem
            problem = public_origin_problem(public_origin, 'the service start (--public-origin)')
            if problem:
                raise ValueError(problem)
            self.public_origin = origin_form(public_origin)
        else:
            self.public_origin = None
        #: A guest interview session's life, idle and absolute, in seconds (kittrial-5bb.672): the
        #: reviewed defaults unless the operator sets them, each within its bounds.
        from interview_links import session_lives
        self.interview_session_idle, self.interview_session_absolute = session_lives(
            interview_session_idle, interview_session_absolute)
        self._failures = {}              # 'account|source group' -> failure times (the pair count)
        self._failures_account = {}      # account -> failure times, any source
        self._failures_source = {}       # source group (SHARED_SOURCE_KEY for the tunnel) -> failure times, any account
        self._slot_pair = {}             # 'account|(shared)' -> time of the last attempt let through in slow mode
        self._slot_account = {}          # account -> time of the last attempt let through in slow mode
        self._slot_source = {}           # source group -> the same
        self._known_sources = {}         # account -> [[source group, time of its last sign-in], ...], at most 4
        self._audit_defer_trim = 0
        self._logins_guard = threading.Lock()
        self._logins_room = threading.Condition(self._logins_guard)   # told whenever a log-in ends
        self._logins_waiting = {}        # address group -> its log-ins waiting for one of its places
        self._logins = 0
        self._logins_by_address = {}     # address group -> its log-ins in flight
        self.logins_turned_away = 0
        self.logins_turned_away_for_address = 0
        self.lookup_max = lookup_max
        self.lookup_window = lookup_window
        self._lookups = {}
        self._self_check_times = {}      # agent id -> times of its recent first-check reports (kittrial-5bb.444)
        self._self_check_throttle_audited = {}   # agent id -> time of its last audited 429 (at most one a window)
        self._note_times = {}        # (from project, to project) -> times of its recent notes (kittrial-5bb.447)
        self._note_throttle_audited = {}   # (from project, to project) -> time of its last audited 429
        self._member_note_times = {}       # (kind, person, project) -> times of recent member notes (kittrial-5bb.508)
        self._member_note_throttle_audited = {}   # (kind, person, project) -> time of its last audited 429

    # -- helpers ---------------------------------------------------------------
    def claim_gate(self, agent_id):
        """The per-agent lock spanning the claim gate's held-set read and write (kittrial-5bb.300).

        Keyed by ``agent_id`` (the agent's stable id and actor namespace head), so two
        concurrent claims or self-assignments by the SAME agent (including under a
        ``<agent>/<label>`` sub-label) serialize while claims by unrelated agents proceed
        concurrently without waiting for each other's tracker reads.
        One service process is the supported setup; this lock is in-memory in that process.
        """
        key = str(agent_id or '')
        if '/' in key:
            key = key.split('/', 1)[0]
        with self._claim_gates_guard:
            gate = self._claim_gates.get(key)
            if gate is None:
                gate = self._claim_gates[key] = threading.RLock()
            return gate

    @property
    def state(self):
        return self.store.state

    def agent_credential_policy(self, *, read_extend_all=None):
        """Effective installation policy. Existing credentials keep their deadlines."""
        saved = stored_agent_credential_policy(self.state)
        if saved is not None:
            effective = dict(saved, source='stored')
            if effective['profile'] == 'office':
                effective['revoke_agent_credentials_on_account_change'] = True
            return effective
        profile = self.agent_credential_profile
        policy = dict(_AGENT_CREDENTIAL_POLICIES[profile], profile=profile, source='profile')
        legacy = self._launch_agent_credential_ttl
        if legacy is not None:
            policy['source'] = 'legacy-launch'
            policy['agent_credential_days'] = legacy // 86400
        policy['agent_credential_warning_days'], policy['agent_credential_urgent_days'] = \
            _default_agent_warning_days(policy['agent_credential_days'])
        override = read_extend_all() if read_extend_all is not None else None
        if override is not None:
            policy['agent_credential_extend_all'] = override is True
        return policy

    @property
    def agent_credential_ttl(self):
        saved = stored_agent_credential_policy(self.state)
        if saved is not None:
            return saved['agent_credential_days'] * 86400
        if self._launch_agent_credential_ttl is not None:
            return self._launch_agent_credential_ttl
        if self.agent_credential_profile == 'home':
            return _AGENT_CREDENTIAL_POLICIES['home']['agent_credential_days'] * 86400
        return self.credential_ttl

    @agent_credential_ttl.setter
    def agent_credential_ttl(self, value):
        self._launch_agent_credential_ttl = value

    def _require_agent_credential_policy_admin(self, principal):
        if principal is None or principal.via != 'session':
            raise forbidden('A superuser session is required for the agent credential policy')
        if not self._refresh_authority(principal).get('superuser'):
            raise forbidden('A superuser session is required for the agent credential policy')

    def read_agent_credential_policy(self, principal, *, read_extend_all=None):
        with self.store.lock:
            self._require_agent_credential_policy_admin(principal)
            return self.agent_credential_policy(read_extend_all=read_extend_all)

    def update_agent_credential_policy(self, principal, changes, reason, request_id=None, *, read_extend_all=None):
        with self.store.lock:
            self._require_agent_credential_policy_admin(principal)
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 200 or not reason.isprintable():
                raise invalid('Give a policy change reason of at most 200 printable characters')
            previous = self.agent_credential_policy()
            switch = 'agent_credential_extend_all'
            override = (read_extend_all() if switch not in changes and previous['source'] != 'stored'
                        and read_extend_all is not None else None)
            if override is not None:
                previous[switch] = override is True
            try:
                profile = validate_agent_credential_profile(changes.get('profile', previous['profile']))
                baseline = previous if profile == previous['profile'] else _AGENT_CREDENTIAL_POLICIES[profile]
                values = {field: changes.get(field, baseline[field]) for field in AGENT_CREDENTIAL_POLICY_FIELDS}
                if override is not None and switch not in changes:
                    values[switch] = previous[switch]
                warning, urgent = 'agent_credential_warning_days', 'agent_credential_urgent_days'
                if (warning not in changes and urgent not in changes
                        and (baseline[warning], baseline[urgent]) ==
                        _default_agent_warning_days(baseline['agent_credential_days'])):
                    values[warning], values[urgent] = _default_agent_warning_days(
                        validate_agent_credential_days(values['agent_credential_days']))
                saved = dict(values, schema_version=1, profile=profile,
                             saved_from=previous.get('saved_from', previous['source']))
                _validate_agent_credential_policy(saved)
                if profile == 'office' and saved['revoke_agent_credentials_on_account_change'] is not True:
                    raise ValueError('Office always revokes agent credentials on account change (decision kittrial-2cic)')
            except ValueError as error:
                raise invalid(str(error)) from None
            edits = {field: {'before': previous[field], 'after': saved[field]}
                     for field in ('profile',) + AGENT_CREDENTIAL_POLICY_FIELDS if previous[field] != saved[field]}
            if edits or previous['source'] != 'stored':
                with self._widening() as change:
                    change.remember(self.state, 'agent_credential_policy')
                    self.state['agent_credential_policy'] = saved
                    event = self.audit(request_id, principal, 'agent-credential-policy.update', 'committed',
                                       actor=principal.actor, reason=reason)
                    event.update(changes=edits, source_before=previous['source'], source_after='stored')
                    change.save()
            return self.agent_credential_policy()

    def cursor_key(self):
        """The per-installation HMAC key for pagination cursors (kept in service state, never in a cursor or response)."""
        with self.store.lock:
            key = self.state.get('cursor_key')
            if not isinstance(key, str) or len(key) < 32:
                key = self.state['cursor_key'] = secrets.token_hex(32)
                self.store.save()
            return key

    def _now(self):
        return self.store.now()

    def _expiry_now(self):
        """The monotone clock every auth expiry is evaluated against.

        ``max(raw now, persisted high_water)`` from the record store
        (:meth:`RecordStore.monotonic_now`). Unlike the store's suspect-aware
        ``trusted_now`` this never runs backwards, so a backward clock step cannot
        revive an expired session, worker credential or reset value, and a forward step
        expires one at once (fail closed; re-issue). Timestamps that are only
        informational (audit events, ``created_at``) stay on the raw clock.

        This is the *monotone half* of an auth expiry; :meth:`_expired` adds the item's
        real age on the raw host clock as the other half, so a floor pinned ahead by a
        corrected forward jump cannot stretch a lifetime.

        kittrial-5bb.592 r5 (ruling 2026-12-04T08:39Z, option 2): each reading is a SQLite commit with an fsync once
        the clock has moved, so while a request clock is open on this thread (``begin_request_clock``: the HTTP
        handler opens one per request, and the blocking wait one per pass) the first reading is the request's and
        every later one on it reuses it. Outside a request every call reads the clock, as before.
        """
        local = self.__dict__.setdefault('_request_clock', threading.local())
        if getattr(local, 'open', False):
            if local.moment is None:
                local.moment = self.store.records.monotonic_now()
            return local.moment
        return self.store.records.monotonic_now()

    def _request_expiry_moment(self):
        """Reuse the auth clock already read for this response."""
        moment = getattr(getattr(self, '_request_clock', None), 'moment', None)
        return self._expiry_now() if moment is None else moment

    def begin_request_clock(self):
        """Open a request clock on this thread: the next ``_expiry_now`` reads, the ones after it reuse that reading.
        Opening it again starts a new reading (the blocking wait does so before each pass)."""
        local = self.__dict__.setdefault('_request_clock', threading.local())
        local.open, local.moment = True, None

    def end_request_clock(self):
        """Close this thread's request clock: every ``_expiry_now`` reads the clock again."""
        local = self.__dict__.setdefault('_request_clock', threading.local())
        local.open, local.moment = False, None

    def _raw_now(self):
        """The raw host clock (:meth:`Store.now`).

        Auth expiry combines this real-lifetime clock with the monotone decision clock.
        """
        return self.store.now()

    def _expired(self, moment, *, expires_at=None, issued_raw=None, lifetime=None):
        """Whether one auth item is expired on EITHER clock.

        ``moment`` is :meth:`_expiry_now`, the monotone decision clock: reaching
        ``expires_at`` expires the item, which is the guarantee that a backward step can
        never revive something already expired. ``issued_raw``/``lifetime`` add the item's
        real lifetime on the raw host clock: ``_raw_now() - issued_raw >= lifetime`` also
        expires it, so a monotone floor left ahead by a corrected forward jump (which is
        where a new item's stamp comes from while the raw clock catches up) can no longer
        stretch a session idle/absolute, worker credential or reset lifetime.

        The monotone comparison is never dropped; the raw one only adds refusals. A
        record that predates the raw stamp (``issued_raw is None``) keeps the monotone
        rule alone rather than failing open.
        """
        if expires_at is not None and moment >= expires_at:
            return True
        if issued_raw is None or lifetime is None:
            return False
        return self._raw_now() - float(issued_raw) >= float(lifetime)

    def _session_expired(self, session, moment):
        try:
            absolute, idle = session['absolute_expires'], session['idle_expires']
            if not math.isfinite(absolute) or not math.isfinite(idle):
                return True
            return self._expired(moment, expires_at=absolute, issued_raw=session.get('issued_raw'),
                                 lifetime=self.session_absolute) or self._expired(
                                     moment, expires_at=idle, issued_raw=session.get('last_used_raw'),
                                     lifetime=self.session_idle)
        except (KeyError, TypeError, ValueError, OverflowError):
            return True

    def _credential_expired(self, credential, moment, *, raw_moment=None):
        """Agent deadlines belong to the key; worker/legacy clock rules stay unchanged.

        Older kits cap issued_raw with their own fixed30-day rule. A longer-lived agent
        key uses their existing legacy path (no issued_raw); this reader still enforces
        BOTH its stored monotone expiry and its explicit raw deadline. Default30 keys
        keep issued_raw too. New fields never change worker/session/reset expiry.

        The stored expiry is additionally capped at 366 days from the most recent
        legitimate write ON READ (kittrial-5bb.294 item 4): issuance and every extension
        stamp ``agent_written_raw``, so a hand-edited store of years is not honoured here
        and an owner's latest extension always buys its full lifetime. A record without
        the field falls back to its issuance stamp. The same shared cap is applied by the
        canonical endpoint.
        """
        if credential.get('agent_id'):
            raw_now = self._raw_now() if raw_moment is None else raw_moment
            return http_authority.agent_credential_expired(credential, moment, raw_now,
                                                           legacy_ttl=self.credential_ttl)
        if credential_age_expired(credential, moment):
            return True
        return self._expired(moment, expires_at=credential.get('expires_at'),
                             issued_raw=credential.get('issued_raw'), lifetime=self.credential_ttl)

    @staticmethod
    def _validate_agent_expiry_stamps(*stamps):
        try:
            for stamp in stamps:
                if not math.isfinite(stamp) or not 1 <= time.gmtime(stamp).tm_year <= 9999:
                    raise ValueError('unrepresentable expiry')
                now_iso(stamp)
        except (ValueError, OverflowError, OSError):
            raise invalid('Agent credential expiry is outside the representable timestamp range') from None

    def _agent_expiry_metadata(self, moment=None, *, raw=None, lifetime=None):
        """Calculate representable deadlines before any agent/credential write."""
        moment = self._expiry_now() if moment is None else moment
        raw = self._raw_now() if raw is None else raw
        lifetime = self.agent_credential_ttl if lifetime is None else lifetime
        expires, raw_expires = moment + lifetime, raw + lifetime
        self._validate_agent_expiry_stamps(expires, raw_expires)
        result = {'expires_at': expires, 'agent_raw_expires_at': raw_expires,
                  'agent_issued_raw': raw, 'agent_written_raw': raw}
        if lifetime <= self.credential_ttl:
            result['issued_raw'] = raw
        return result

    def _live_item_expired(self, moment, principal):
        """Whether the live session/credential behind ``principal`` is expired on either
        clock.

        The read-only companion of :meth:`_refresh_authority` for decisions that do not
        take ``store.lock`` (a capability listing). Revocation is included so the two
        paths agree.
        """
        if principal is None:
            return True
        if principal.via == 'session':
            session = self.state['sessions'].get(principal.session_hash)
            return session is None or session.get('revoked') or self._session_expired(session, moment)
        if principal.via == 'credential':
            credential = self.state['credentials'].get(principal.credential_id)
            if credential is None or credential.get('revoked') or self._credential_expired(credential, moment):
                return True
            if credential.get('agent_id'):
                agent = self.state['agents'].get(credential['agent_id'])
                return not isinstance(agent, dict) or not agent.get('enabled')
            return False
        return True

    def audit(self, request_id, principal, action, outcome, *, project_id=None, reason=None,
              actor=None, requirement_id=None, original_operation_id=None, recovery_operation_id=None,
              metadata=None):
        """Append one redacted audit event. Secrets and payloads must never reach here."""
        event = {
            'time': now_iso(self._now()),
            'request_id': request_id,
            'user_id': principal.user_id if principal else None,
            'actor': actor,
            'credential_id': principal.credential_id if principal else None,
            'project_id': project_id,
            'action': action,
            'outcome': outcome,
            'reason': (str(reason)[:200] if reason else None),
        }
        if requirement_id is not None:
            event.update(requirement_id=requirement_id, original_operation_id=original_operation_id,
                         recovery_operation_id=recovery_operation_id)
        if metadata:
            event.update(metadata)
        with self.store.lock:
            self.state['audit'].append(event)
            if not self._audit_defer_trim and len(self.state['audit']) > AUDIT_LIMIT:
                del self.state['audit'][:len(self.state['audit']) - AUDIT_LIMIT]
        return event

    @contextmanager
    def _widening(self):
        """Hold one authority-widening mutation; a failed save takes it back out of memory (kittrial-5bb.487).

        Use inside ``with self.store.lock``. Call ``change.remember(container, key)`` before each
        write and ``change.save()`` instead of ``self.store.save()``. Any exception before that
        save succeeded undoes what was remembered and re-raises, so the route's answer is the
        one it was before (500, or "cannot say" for a lock wait) and is true: nothing was done.
        An exception after a successful save undoes nothing.
        """
        self._audit_defer_trim += 1     # before _Widening reads the audit's length (review of .487 F1)
        try:
            change = _Widening(self)
            yield change
        except BaseException:
            if not change.saved:
                change.undo()
            raise
        finally:
            self._audit_defer_trim -= 1
            if not self._audit_defer_trim and len(self.state['audit']) > AUDIT_LIMIT:
                del self.state['audit'][:len(self.state['audit']) - AUDIT_LIMIT]

    def _save_narrowing(self):
        """Save a NARROWING; if the save fails it keeps its effect in memory (kittrial-5bb.487).

        A revocation, demotion, removal or disable that could not be saved still holds for every
        request this service answers (the fail-safe side, as credential revocation already does).
        The state is marked unsaved, so the next save writes it, and the exception is marked
        ``kept_narrowing`` so the route records a ``committed-unsaved`` audit event that the next
        save writes with it. Until then the change is in memory only: if the service stops before
        a save succeeds, it is lost with the rest of the unsaved state, and the owner, who was told
        the outcome could not be confirmed, must do it again.
        """
        try:
            self.store.save()
        except Exception as error:
            try:
                error.kept_narrowing = True
            except AttributeError:
                pass
            if self.store.unsaved_since is None:
                self.store.unsaved_since = self.store.clock()
            raise

    def _username(self, username):
        if not isinstance(username, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{1,63}',
                                                            username):
            raise invalid('Username must be 2-64 characters of letters, digits, . _ @ -')
        return username

    def _user(self, user_id):
        user = self.state['users'].get(user_id)
        if user is None:
            raise not_found('Account not found')
        return user

    # -- bootstrap (operator, out of band; never an HTTP route) -----------------
    @classmethod
    def bootstrap_superuser(cls, store, username, password, display_name=None,
                            password_min_length=DEFAULT_PASSWORD_MIN):
        """Create the first protected superuser. Refuses once any account exists."""
        minimum = validate_password_min_length(password_min_length)
        with store.lock:
            if store.state['users']:
                raise conflict('A superuser already exists')
            service = cls(store)
            username = service._username(username)
            user = {
                'id': 'usr_' + secrets.token_hex(8),
                'username': username,
                'display_name': display_name or username,
                'password': hash_password(password, minimum=minimum),
                'superuser': True,
                'disabled': False,
                'created_at': now_iso(store.now()),
            }
            with service._widening() as change:
                change.created(store.state['users'], user['id'])
                change.remember(store.state['usernames'], username.lower())
                store.state['users'][user['id']] = user
                store.state['usernames'][username.lower()] = user['id']
                change.save()
            service.audit(None, None, 'bootstrap', 'committed', reason='superuser created')
            return user

    # -- accounts --------------------------------------------------------------
    def create_user(self, principal, username, display_name=None):
        self._require_superuser(principal)
        username = self._username(username)
        with self.store.lock:
            if username.lower() in self.state['usernames']:
                raise conflict('Username already exists')
            user = {
                'id': 'usr_' + secrets.token_hex(8),
                'username': username,
                'display_name': display_name or username,
                'password': None,
                'superuser': False,
                'disabled': False,
                'created_at': now_iso(self._now()),
            }
            with self._widening() as change:
                change.created(self.state['users'], user['id'])
                change.remember(self.state['usernames'], username.lower())
                self.state['users'][user['id']] = user
                self.state['usernames'][username.lower()] = user['id']
                change.save()
        return self._public_user(user)

    def list_users(self, principal):
        self._require_superuser(principal)
        return [self._public_user(u) for u in self.state['users'].values()]

    def _public_user(self, user):
        view = {'id': user['id'], 'username': user['username'],
                'display_name': user['display_name'], 'disabled': user['disabled'],
                'superuser': user['superuser'], 'created_at': user['created_at']}
        # Additive (kittrial-5bb.118 part 2): the "may create projects" grant, and how
        # many of this account's projects count toward it. This view is what a superuser's
        # account list returns and what an account is told about itself at sign-in.
        grant = project_grant(user)
        view['project_grant'] = ({'limit': grant['limit'], 'granted_by': grant['granted_by'],
                                  'granted_at': grant.get('granted_at')} if grant else None)
        view['projects_created'] = len(created_projects(self.state, user['id']))
        return view

    # -- "may create projects" (kittrial-5bb.118 part 2) -------------------------
    def set_project_grant(self, principal, user_id, limit=None, request_id=None):
        """A superuser lets a named account create projects, up to ``limit`` at a time.

        Session authority only. The grant is per account, revocable, and audited with
        who granted it; an agent or worker credential never has it (``decide`` refuses
        the capability for every credential, whoever issued it).
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change who may create projects')
        if limit is None:
            limit = GRANT_LIMIT_DEFAULT
        if type(limit) is not int or not 1 <= limit <= GRANT_LIMIT_MAX:
            raise invalid('limit must be a whole number from 1 to %d' % GRANT_LIMIT_MAX)
        with self.store.lock:
            self._refresh_authority(principal)
            if not principal.superuser:
                raise forbidden('Superuser authority required')
            user = self._user(user_id)
            if user.get('disabled'):
                raise conflict('That account is disabled')
            before = project_grant(user)
            with self._widening() as change:
                change.remember(user, 'project_grant')
                user['project_grant'] = {'limit': limit, 'granted_by': principal.user_id,
                                         'granted_at': now_iso(self._now())}
                self.audit(request_id, principal, 'accounts.project-grant', 'committed',
                           reason='account=%s %s limit=%d%s' % (
                               user_id, 'changed' if before else 'granted', limit,
                               ' (was %d)' % before['limit'] if before else ''))
                change.save()
            return self._public_user(user)

    def clear_project_grant(self, principal, user_id, request_id=None):
        """Take the grant away. Projects the account already created are untouched."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change who may create projects')
        with self.store.lock:
            self._refresh_authority(principal)
            if not principal.superuser:
                raise forbidden('Superuser authority required')
            user = self._user(user_id)
            had = project_grant(user)
            user.pop('project_grant', None)
            self.audit(request_id, principal, 'accounts.project-grant', 'committed',
                       reason='account=%s %s' % (user_id, 'revoked (limit was %d)' % had['limit'] if had
                                                 else 'revoked (none held)'))
            self._save_narrowing()
            return self._public_user(user)

    def host_creation(self, principal):
        """Whether this principal may create a project on the host now, and its numbers.

        ``{'allowed', 'limit', 'used', 'reason'}``; ``limit`` is None for a superuser.
        Never raises: the page uses it to decide what to show.
        """
        if principal is None or principal.via == 'credential':
            return {'allowed': False, 'limit': None, 'used': 0, 'reason': 'credential'}
        with self.store.lock:
            user = self.state['users'].get(principal.user_id) or {}
            used = len(created_projects(self.state, principal.user_id))
            if user.get('superuser'):
                return {'allowed': True, 'limit': None, 'used': used, 'reason': None}
            grant = project_grant(user)
            if grant is None:
                return {'allowed': False, 'limit': None, 'used': used, 'reason': 'no-grant'}
            return {'allowed': used < grant['limit'], 'limit': grant['limit'], 'used': used,
                    'reason': None if used < grant['limit'] else 'limit'}

    def register_host_created(self, principal, project_id, name, creation, operation=None):
        """Write the web record of a project the host has just finished creating.

        The creator is the only member, as owner. ``registered_by`` is set so that this
        kit and the one before it serve the record (the earlier kit reads that mark as
        "a superuser stood behind this mapping"; here a superuser stood behind the
        grant). ``host_created`` says how the record came to be; its ``operation`` is the
        digest of the request's identity, by which the creator's exact repeat of that
        request is known again (kittrial-5bb.156).
        """
        with self.store.lock:
            self._refresh_authority(principal)
            existing = self.state['projects'].get(project_id)
            if existing is not None:
                if existing.get('created_by') == principal.user_id and existing.get('host_created'):
                    return self.project_view(principal, project_id)      # the same creation, written already
                raise conflict('A project with that identifier is already registered')
            self._validate_project_name(name)
            user = self.state['users'].get(principal.user_id) or {}
            grant = project_grant(user)
            # Not taken back on a failed save (kittrial-5bb.487): the host has already created the project, so
            # this records a fact rather than granting anything new; kept in memory, the creator's same request
            # registers it again (kittrial-5bb.156, tests/test_http_project_create.py HeldLockTests). Kept the
            # way a narrowing is: marked unsaved and audited ``committed-unsaved`` (review of .487 F4b).
            self.state['projects'][project_id] = {
                'id': project_id, 'name': name, 'created_by': principal.user_id,
                'created_at': now_iso(self._now()), 'archived': False,
                'registered_by': principal.user_id,
                'host_created': {'by': principal.user_id, 'at': now_iso(self._now()),
                                 'adopted': bool(creation.get('adopted')), 'operation': operation,
                                 'grant_limit': None if user.get('superuser') else (grant or {}).get('limit'),
                                 'granted_by': None if user.get('superuser') else (grant or {}).get('granted_by')},
            }
            self.state['memberships'][project_id] = {principal.user_id: 'owner'}
            self._save_narrowing()
            return self.project_view(principal, project_id)

    def _account_change_keep_permitted(self):
        try:
            policy = self.agent_credential_policy()
        except Exception:
            return False
        return policy.get('profile') == 'home' and \
            policy.get('revoke_agent_credentials_on_account_change') is False

    def _always_revoked_on_account_change(self, credential):
        """kittrial-5bb.674 r6 (674r5-r01): an interview credential, and any credential of a flagged interviewer
        agent, ends with every account change, whatever the .631 policy says about agent credentials. Interview
        credentials end with the owner's account (INTERVIEW_LINKS_DESIGN 2.6); the policy's keep choice is for
        ordinary agents."""
        if http_authority.INTERVIEW_SCOPE in (credential.get('scopes') or ()):
            return True
        agent_id = credential.get('agent_id')
        return bool(agent_id) and http_authority._agent_is_interviewer(self.state, agent_id)

    def _account_change_revocation(self, requested=None):
        keep_permitted = self._account_change_keep_permitted()
        if requested is None:
            return not keep_permitted
        if type(requested) is not bool:
            raise invalid('revoke_agent_credentials_on_account_change must be a boolean')
        if requested is False and not keep_permitted:
            raise invalid('The effective agent credential policy requires revocation on account change')
        return requested

    def _reset_revocation(self, record):
        frozen = record.get('revoke_agent_credentials_on_account_change')
        if type(frozen) is not bool:
            return True
        return frozen or not self._account_change_keep_permitted()

    def _account_change_impact(self, user_id, revoke):
        items = []
        for credential_id, credential in self.state['credentials'].items():
            agent_id = credential.get('agent_id')
            if credential.get('user_id') != user_id or not agent_id or credential.get('revoked'):
                continue
            agent = self.state['agents'].get(agent_id) or {}
            ends = revoke or self._always_revoked_on_account_change(credential)
            items.append({'agent_id': agent_id, 'agent_name': agent.get('name') or agent_id,
                          'credential_id': credential_id,
                          'disposition': 'revoke' if ends else 'keep'})
        items.sort(key=lambda item: item['credential_id'])
        return {'revoke_agent_credentials_on_account_change': revoke, 'agent_credentials': items}

    def _account_change_audit(self, user_id, revoke, owner_agents=False):
        target, kept, agent_ids = [], [], set()
        for credential_id, credential in self.state['credentials'].items():
            if credential.get('user_id') != user_id or credential.get('revoked'):
                continue
            agent_id = credential.get('agent_id')
            if agent_id:
                agent_ids.add(agent_id)
            if agent_id and not revoke and not self._always_revoked_on_account_change(credential):
                kept.append(credential_id)
            else:
                target.append(credential_id)
        result = {'agent_ids': sorted(agent_ids), 'target_credential_ids': sorted(target),
                  'kept_credential_ids': sorted(kept),
                  'revoke_agent_credentials_on_account_change': revoke}
        if owner_agents:
            result['owner_agent_ids'] = sorted(
                agent_id for agent_id, agent in self.state['agents'].items()
                if agent.get('owner') == user_id)
        return result

    def _account_reset_issue_audit(self, user_id, revoke):
        audit = self._account_change_audit(user_id, revoke)
        audit['projected_agent_ids'] = audit.pop('agent_ids')
        audit['projected_target_credential_ids'] = audit.pop('target_credential_ids')
        audit['projected_kept_credential_ids'] = audit.pop('kept_credential_ids')
        return audit

    def change_password(self, principal, user_id, current_password, new_password,
                        source='local', shared_source=False, preview=False):
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required for password changes')
        with self.store.lock:
            self._refresh_authority(principal)
            user = self._user(user_id)
            if not principal.superuser and principal.user_id != user_id:
                raise not_found('Account not found')
            if not principal.superuser:
                # Guessing the current password is guessing the sign-in password: it is held to the
                # same counts, and a wrong guess feeds them (kittrial-5bb.501 F4). A superuser's
                # change names no current password, so there is nothing to guess and no count.
                self._check_throttle(user['username'], source, shared_source)
                if not verify_password(user.get('password'), current_password or ''):
                    self._record_failure(user['username'], source, shared_source)
                    raise forbidden('Current password is incorrect')
            _validate_password(new_password, self.password_min_length)
            if verify_password(user.get('password'), new_password):
                raise invalid('New password must differ from the current password')
            revoke = self._account_change_revocation()
            impact = self._account_change_impact(user_id, revoke)
            if preview:
                return dict(impact, id=user_id, preview=True)
            audit = self._account_change_audit(user_id, revoke)
            try:
                with self._widening() as change:
                    # The new secret is undone if it cannot be saved; the sessions and credentials it
                    # ended stay ended (a narrowing keeps its effect, kittrial-5bb.487).
                    change.remember(user, 'password')
                    change.remember(user, 'reset_token')
                    user['password'] = hash_password(new_password, minimum=self.password_min_length)
                    if user.get('reset_token'):
                        user.pop('reset_token')
                    # A pending reset value must not outlive the password it was meant to replace
                    # (kittrial-5bb.501 F2); the same loop as issue_reset. A narrowing: a failed save
                    # keeps it deleted.
                    for existing, pending in list(self.state['reset_tokens'].items()):
                        if pending['user_id'] == user_id and not pending['used']:
                            del self.state['reset_tokens'][existing]
                    self._revoke_sessions_for(user_id)
                    self._revoke_credentials_for(user_id, revoke_agent_credentials=revoke)
                    change.save(keeps_narrowing=True)
            except Exception as error:
                if getattr(error, 'kept_narrowing', False):
                    error.account_change_audit = audit
                raise
        return {'id': user_id, 'changed': True, '_account_change_audit': audit}

    def issue_reset(self, principal, user_id, request_id=None,
                    revoke_agent_credentials_on_account_change=None):
        self._require_superuser(principal)
        with self.store.lock:
            user = self._user(user_id)
            revoke = self._account_change_revocation(revoke_agent_credentials_on_account_change)
            impact = self._account_change_impact(user_id, revoke)
            audit = self._account_reset_issue_audit(user_id, revoke)
            token = new_token()
            # Issued on the monotone clock, so a value issued during a forward jump that
            # is later corrected never lives past its TTL on that same clock. The raw
            # issuance is stored too, so the real TTL still bounds it while the monotone
            # floor is pinned ahead of the corrected host clock.
            moment = self._expiry_now()
            raw = self._raw_now()
            # Reissuing invalidates any previous pending reset for the account.
            superseded = False
            for existing, record in list(self.state['reset_tokens'].items()):
                if record['user_id'] == user_id and not record['used']:
                    del self.state['reset_tokens'][existing]
                    superseded = True
            audit['withdrawn_previous_reset'] = superseded
            try:
                with self._widening() as change:
                    change.created(self.state['reset_tokens'], token_hash(token))
                    self.state['reset_tokens'][token_hash(token)] = {
                        'user_id': user_id,
                        'issued_at': moment,
                        'issued_raw': raw,
                        'expires_at': moment + self.reset_ttl,
                        'used': False,
                        'issued_by': principal.user_id,
                        'revoke_agent_credentials_on_account_change': revoke,
                    }
                    # The new value is undone if it cannot be saved; a previous one it replaced stays
                    # withdrawn (a narrowing keeps its effect, kittrial-5bb.487).
                    change.save(keeps_narrowing=superseded)
            except Exception as error:
                if getattr(error, 'kept_narrowing', False):
                    error.account_change_audit = audit
                raise
        # The value is returned once, to the authenticated superuser, and never stored.
        return dict(impact, id=user_id, reset_value=token,
                    expires_at=now_iso(moment + self.reset_ttl), single_use=True,
                    _account_change_audit=audit)

    def redeem_reset(self, identifier, reset_value, new_password, source='local',
                     shared_source=False, exact_id=False, preview=False):
        _validate_password(new_password, self.password_min_length)
        supplied = identifier if isinstance(identifier, str) else ''
        normalized = supplied.lower()
        digest = token_hash(reset_value)
        with self.store.lock:
            # kittrial-5bb.592 r2 (anonymous-paths-refresh): an anonymous path reads the current image too, so a
            # reset a restore-new revoked is refused, and its save is not made against a superseded image.
            self.store.refresh_authority(reload=True)
            moment = self._expiry_now()
            named_user_id = self.state['usernames'].get(normalized)
            named_user = self.state['users'].get(named_user_id) if named_user_id else None
            direct_user = self.state['users'].get(supplied)
            throttle_names = []
            for candidate in (direct_user, None if exact_id else named_user):
                if isinstance(candidate, dict) and candidate['username'] not in throttle_names:
                    throttle_names.append(candidate['username'])
            if not throttle_names:
                throttle_names.append(normalized)
            pending_slots = []
            for throttle_name in throttle_names:
                self._check_throttle(throttle_name, source, shared_source, deferred_slots=pending_slots)
            for slots, key, now, interval in pending_slots:
                self._take_slot(slots, key, now, interval)
            record = self.state['reset_tokens'].get(digest)
            token_user_id = record.get('user_id') if isinstance(record, dict) else None
            user = self.state['users'].get(token_user_id) if token_user_id else None
            matches = isinstance(user, dict) and (
                supplied == token_user_id or (not exact_id and named_user_id == token_user_id))
            usable = isinstance(record, dict) and matches and not record['used'] and \
                not self._expired(moment, expires_at=record['expires_at'],
                                  issued_raw=record.get('issued_raw'), lifetime=self.reset_ttl) and \
                isinstance(user, dict) and not user.get('disabled')
            if not usable:
                for throttle_name in throttle_names:
                    self._record_failure(throttle_name, source, shared_source)
                raise unauthenticated('Invalid or expired reset value')
            revoke = self._reset_revocation(record)
            impact = self._account_change_impact(token_user_id, revoke)
            if preview:
                return dict(impact, id=token_user_id, preview=True)
            audit = self._account_change_audit(token_user_id, revoke)
            try:
                with self._widening() as change:
                    # The new password is undone and the reset value stays usable if this cannot be
                    # saved; the sessions and credentials it ended stay ended (kittrial-5bb.487).
                    change.remember(record, 'used')
                    change.remember(user, 'password')
                    record['used'] = True
                    user['password'] = hash_password(new_password, minimum=self.password_min_length)
                    self._revoke_sessions_for(token_user_id)
                    self._revoke_credentials_for(token_user_id, revoke_agent_credentials=revoke)
                    self._record_success(user['username'], source, shared_source)
                    change.save(keeps_narrowing=True)
            except Exception as error:
                if getattr(error, 'kept_narrowing', False):
                    error.reset_user_id = token_user_id
                    error.account_change_impact = impact
                    error.account_change_audit = audit
                raise
        return {'id': token_user_id, 'password_set': True, '_account_change_audit': audit}

    def _assert_not_final_owner(self, user_id):
        """Refuse any change that would leave an active project with zero owners.

        This applies to every caller including a superuser: the invariant protects
        the project record, not the caller. Recovery is an explicit, accepted
        operation: assign ``owner`` to another member first (which atomically
        creates a second owner), then demote or disable the previous one.
        """
        for pid, members in self.state['memberships'].items():
            if members.get(user_id) == 'owner' and \
                    sum(1 for role in members.values() if role == 'owner') <= 1:
                raise conflict('The final active project owner cannot be removed, demoted '
                               'or disabled; assign another owner first', {'project': pid})

    def disable_user(self, principal, user_id, preview=False):
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to disable an account')
        with self.store.lock:
            self._refresh_authority(principal)
            user = self._user(user_id)
            if not principal.superuser and principal.user_id != user_id:
                raise not_found('Account not found')
            if user['superuser']:
                raise conflict('The superuser account cannot be disabled')
            # The final-owner invariant is enforced for every caller, including a
            # superuser disabling a project's sole owner.
            self._assert_not_final_owner(user_id)
            revoke = self._account_change_revocation()
            impact = self._account_change_impact(user_id, revoke)
            if preview:
                return dict(impact, id=user_id, preview=True)
            audit = self._account_change_audit(user_id, revoke, owner_agents=True)
            try:
                user['disabled'] = True
                # A pending reset value must not outlive the account's use either (kittrial-5bb.501 r2,
                # review item b): the same loop as change_password and issue_reset.
                for existing, record in list(self.state['reset_tokens'].items()):
                    if record['user_id'] == user_id and not record['used']:
                        del self.state['reset_tokens'][existing]
                self._revoke_sessions_for(user_id)
                self._revoke_credentials_for(user_id, revoke_agent_credentials=revoke)
                self._save_narrowing()
            except Exception as error:
                error.account_change_audit = audit
                raise
        return {'id': user_id, 'disabled': True, '_account_change_audit': audit}

    def _require_superuser(self, principal):
        with self.store.lock:
            self._refresh_authority(principal)
            if not principal.superuser:
                raise forbidden('Superuser authority required')

    def _revoke_sessions_for(self, user_id):
        for digest, session in self.state['sessions'].items():
            if session['user_id'] == user_id:
                session['revoked'] = True

    def _revoke_credentials_for(self, user_id, revoke_agent_credentials=True):
        revoked_iso = now_iso(self._now())
        agents = self.state.get('agents') or {}
        for credential in self.state['credentials'].values():
            if credential['user_id'] == user_id and (
                    revoke_agent_credentials or not credential.get('agent_id')
                    or self._always_revoked_on_account_change(credential)):
                if not credential.get('revoked'):
                    credential['revoked'] = True
                    credential['revoked_at'] = revoked_iso
                    aid = credential.get('agent_id')
                    agent = agents.get(aid) if aid else None
                    if isinstance(agent, dict):
                        self._record_agent_credential_end(agent, credential)

    # -- login, sessions and credentials ---------------------------------------
    def _throttle_key(self, username, source, shared_source=False):
        """The pair key: the account and the source's group (one /64 for IPv6), not the raw address."""
        return '%s|%s' % ((username or '').lower(), self._source_key(source, shared_source))

    @staticmethod
    def _source_key(source, shared_source=False):
        return SHARED_SOURCE_KEY if shared_source else address_group(source or 'local')

    def _is_known_source(self, account, group, now):
        for known, moment in self._known_sources.get(account, ()):
            if known == group and now - moment <= KNOWN_SOURCE_SECONDS:
                return True
        return False

    def _note_known_source(self, account, group, now):
        entries = [entry for entry in self._known_sources.get(account, [])
                   if entry[0] != group and now - entry[1] <= KNOWN_SOURCE_SECONDS]
        entries.append([group, now])
        if account not in self._known_sources and len(self._known_sources) >= THROTTLE_KEY_CAP:
            for stale in [k for k, v in self._known_sources.items() if now - v[-1][1] > KNOWN_SOURCE_SECONDS]:
                del self._known_sources[stale]
            if len(self._known_sources) >= THROTTLE_KEY_CAP:
                del self._known_sources[min(self._known_sources, key=lambda k: self._known_sources[k][-1][1])]
        self._known_sources[account] = entries[-KNOWN_SOURCES_PER_ACCOUNT:]

    def _slot_wait(self, slots, key, now, interval):
        """Seconds until the next checked attempt of ``key`` in slow mode (0: one may go now)."""
        last = slots.get(key)
        if last is None or not 0 <= now - last < interval:
            return 0
        return max(1, int(math.ceil(interval - (now - last))))

    def _take_slot(self, slots, key, now, interval):
        if key not in slots and len(slots) >= THROTTLE_KEY_CAP:
            for stale in [k for k, v in slots.items() if now - v >= interval]:
                del slots[stale]
            if len(slots) >= THROTTLE_KEY_CAP:
                del slots[min(slots, key=slots.get)]
        slots[key] = now

    def _check_throttle(self, username, source, shared_source=False, deferred_slots=None):
        """Refuse with 429 when this attempt is over a limit; raises nothing when it may be checked.

        The pair count (account, source group) refuses outright, as it always did, with a
        Retry-After saying when its oldest counted failure leaves the window, except on the
        SHARED source (kittrial-5bb.501 r2, review item a): there everybody is one group, so
        a hard pair limit would let anyone on the tunnel lock any account out by name. On the
        shared source an over-limit pair only slows, one checked attempt per
        PAIR_SLOT_SECONDS. The two aggregate counts, per account and per source group, only
        slow too: over its limit a count lets one checked attempt through per slot and
        answers 429 with Retry-After for the rest. Every wait is worked out first and the
        slots are taken only when the attempt goes through, all under the store's lock, so
        two at once cannot both take a slot and a refused attempt takes none. A caller checking
        several names can defer the exact writes to one commit after every name passes. A source
        that signed in to this account in the last 30 days skips both aggregates: someone failing
        against the name elsewhere cannot lock its user out.
        """
        with self.store.lock:
            now = self._now()
            account = (username or '').lower()
            group = self._source_key(source, shared_source)
            pair = '%s|%s' % (account, group)
            pair_over = _count_recent(self._failures, pair, now, LOGIN_WINDOW_SECONDS) >= self.login_max_attempts
            if pair_over and not shared_source:
                times = self._failures[pair]
                oldest = times[len(times) - self.login_max_attempts]
                error = throttled()
                # A failure counts while it is no older than the window, so it drops out one moment AFTER
                # oldest + window: a client that waits exactly this long is checked again.
                error.retry_after = max(1, int(math.floor(oldest + LOGIN_WINDOW_SECONDS - now)) + 1)
                raise error
            known = self._is_known_source(account, group, now)
            account_over = not known and _count_recent(self._failures_account, account, now,
                                                       ACCOUNT_FAIL_WINDOW) >= ACCOUNT_FAIL_LIMIT
            source_limit = SHARED_SOURCE_FAIL_LIMIT if shared_source else SOURCE_FAIL_LIMIT
            source_over = not known and _count_recent(self._failures_source, group, now,
                                                      SOURCE_FAIL_WINDOW) >= source_limit
            if not (pair_over or account_over or source_over):
                return
            wait = max(self._slot_wait(self._slot_pair, pair, now, PAIR_SLOT_SECONDS) if pair_over else 0,
                       self._slot_wait(self._slot_account, account, now, ACCOUNT_SLOT_SECONDS) if account_over else 0,
                       self._slot_wait(self._slot_source, group, now, SOURCE_SLOT_SECONDS) if source_over else 0)
            if wait:
                error = throttled('Too many sign-in attempts. Try again in %d seconds.' % wait)
                error.retry_after = wait
                raise error
            writes = []
            if pair_over:
                writes.append((self._slot_pair, pair, now, PAIR_SLOT_SECONDS))
            if account_over:
                writes.append((self._slot_account, account, now, ACCOUNT_SLOT_SECONDS))
            if source_over:
                writes.append((self._slot_source, group, now, SOURCE_SLOT_SECONDS))
            if deferred_slots is not None:
                deferred_slots.extend(writes)
                return
            for slots, key, checked_at, interval in writes:
                self._take_slot(slots, key, checked_at, interval)

    def _record_failure(self, username, source, shared_source=False):
        """One failure feeds all three counts, from a known source too."""
        with self.store.lock:
            now = self._now()
            account = (username or '').lower()
            group = self._source_key(source, shared_source)
            _count_add(self._failures, '%s|%s' % (account, group), now, LOGIN_WINDOW_SECONDS,
                       self.login_max_attempts)
            _count_add(self._failures_account, account, now, ACCOUNT_FAIL_WINDOW, ACCOUNT_FAIL_LIMIT)
            _count_add(self._failures_source, group, now, SOURCE_FAIL_WINDOW,
                       SHARED_SOURCE_FAIL_LIMIT if shared_source else SOURCE_FAIL_LIMIT)

    def _record_success(self, username, source, shared_source=False):
        """A success clears this pair only (not the aggregates, which an attacker with an account of
        their own could otherwise reset) and makes the source known to the account."""
        with self.store.lock:
            account = (username or '').lower()
            group = self._source_key(source, shared_source)
            self._failures.pop('%s|%s' % (account, group), None)
            self._note_known_source(account, group, self._now())

    #: Log-in attempts in flight at once: one being checked and the rest waiting their turn
    #: (the check is made under the state lock, one at a time, about 0.1 s each). One more is
    #: answered busy at once, before any check, so that a flood of attempts costs neither
    #: memory nor a queue without end (kittrial-5bb.170).
    LOGINS_AT_ONCE = 16
    LOGIN_BUSY = 'Too many people are logging in at this moment. Try again in a few seconds.'
    #: Of those places, how many one client address may hold (its ``address_group``; the
    #: address is the forwarded one only when a trusted proxy sent it). Without it about 20
    #: looping connections from one address, with no credentials, held all 16 places and
    #: kept every log-in out for as long as they ran (review of kittrial-5bb.170). A quarter:
    #: whatever one address sends, twelve places are left to the others, somebody with a
    #: place waits behind at most fifteen checks, and it takes four addresses acting
    #: together to fill them all. (Half was tried and measured: two addresses were then
    #: enough, and a person at another address waited several seconds to not at all behind
    #: one flooding address with a full audit log.) 0: no share per address (the service's
    #: own settings do not offer it: they take 1 to LOGINS_AT_ONCE).
    LOGINS_PER_ADDRESS = 4
    #: A log-in over its address's share is not turned away at once: it waits this long for
    #: one of its address's places. An office behind one router is one address, and its
    #: people logging in together at nine in the morning are each checked in a tenth of a
    #: second: the fifth to the tenth wait a moment and get in, where an instant refusal sent
    #: six of ten away. A flooding address gains nothing: it still holds four places and no
    #: more. After the wait the answer is the refusal it always was.
    LOGIN_WAIT_SECONDS = 2.0
    #: How many log-ins of one address may wait like that at once; one more is refused at
    #: once. Each waiter holds its connection's thread, so this bounds what a flooding
    #: address can park: 4 in flight and 12 waiting, however many connections it has.
    LOGIN_WAITERS_PER_ADDRESS = 12
    LOGIN_BUSY_ADDRESS = ('Too many log-ins from your address are being checked at this moment. '
                          'Try again in a few seconds.')

    def login(self, username, password, source='local', request_id=None, shared_source=False):
        """Uniform failure response; never reveals whether the account exists.

        ``shared_source``: the source is not one client's address but the address everybody
        arrives from (a trusted proxy that forwarded no address: the SSH tunnel of the
        first install). Such a log-in has no share per address to be held to, as its
        connection has no limit per address; the places in all still bound it.
        """
        group = None if shared_source else address_group(source or 'local')
        with self._logins_room:
            until, waiting = None, False
            while True:
                mine = self._logins_by_address.get(group, 0)
                if group is not None and self.LOGINS_PER_ADDRESS and mine >= self.LOGINS_PER_ADDRESS:
                    # Over its address's share: a short wait for one of that address's places.
                    if until is None:
                        until = time.monotonic() + self.LOGIN_WAIT_SECONDS
                        waiting = self._logins_waiting.get(group, 0) < self.LOGIN_WAITERS_PER_ADDRESS
                        if waiting:
                            self._logins_waiting[group] = self._logins_waiting.get(group, 0) + 1
                    left = until - time.monotonic()
                    if waiting and left > 0:
                        self._logins_room.wait(left)
                        continue
                    refused = self.LOGIN_BUSY_ADDRESS
                    self.logins_turned_away_for_address += 1
                elif self._logins >= self.LOGINS_AT_ONCE:
                    refused = self.LOGIN_BUSY
                else:
                    refused = None
                    self._logins += 1
                    if group is not None:
                        self._logins_by_address[group] = mine + 1
                break
            if waiting:
                parked = self._logins_waiting.get(group, 0) - 1
                if parked > 0:
                    self._logins_waiting[group] = parked
                else:
                    self._logins_waiting.pop(group, None)
            if refused:
                self.logins_turned_away += 1
        if refused:
            # Nothing was checked and nothing is counted against the name or the address, and
            # no count is cleared either. Not audited per attempt: a flood must not fill the
            # audit log.
            raise busy(refused, retry_after=5)
        try:
            return self._login(username, password, source, request_id, shared_source)
        finally:
            with self._logins_room:
                self._logins -= 1
                if group is not None:
                    left = self._logins_by_address.get(group, 0) - 1
                    if left > 0:
                        self._logins_by_address[group] = left
                    else:
                        self._logins_by_address.pop(group, None)
                self._logins_room.notify_all()            # a place is free: whoever waits for one of this address's looks again

    def _login(self, username, password, source, request_id, shared_source=False):
        try:
            self._check_throttle(username, source, shared_source)
        except HttpError:
            self.audit(request_id, None, 'login', 'throttled', reason='rate limited')
            self.store.save()
            raise
        with self.store.lock:
            self.store.refresh_authority(reload=True)
            user_id = self.state['usernames'].get((username or '').lower())
            user = self.state['users'].get(user_id) if user_id else None
            # An account with no password yet (invited) is checked against the dummy too, so it
            # costs the same one scrypt as a missing account and a wrong password (kittrial-5bb.501 F1).
            verifier = (user.get('password') if user else None) or _dummy_verifier()
            good = verify_password(verifier, password or '')
            if not user or not good or user['disabled'] or not user.get('password'):
                self._record_failure(username, source, shared_source)
                self.audit(request_id, None, 'login', 'failed', reason='invalid credentials')
                self.store.save()
                raise unauthenticated('Invalid credentials')
            if needs_rehash(user['password']):
                user['password'] = hash_password(password)
            token, csrf = new_token(), new_token()
            # The session's lifecycle is stamped on the monotone clock, so a session
            # issued during a forward jump that is later corrected does not live late.
            # The raw issuance/last-use stamps preserve the real idle and absolute
            # lifetimes while that monotone floor is still pinned ahead.
            moment = self._expiry_now()
            raw = self._raw_now()
            with self._widening() as change:
                # A session whose save failed is taken back: its token was never handed out (kittrial-5bb.487).
                change.created(self.state['sessions'], token_hash(token))
                self.state['sessions'][token_hash(token)] = {
                    'user_id': user['id'],
                    'issued_at': moment,
                    'issued_raw': raw,
                    'last_used': moment,
                    'last_used_raw': raw,
                    'idle_expires': moment + self.session_idle,
                    'absolute_expires': moment + self.session_absolute,
                    'revoked': False,
                    'csrf': csrf,
                }
                self._record_success(username, source, shared_source)
                self.audit(request_id, Principal(user['id'], user['display_name'],
                                                 user['superuser'], 'session', user['id']),
                           'login', 'committed')
                change.save()
        return {'session_token': token, 'csrf_token': csrf,
                'expires_at': now_iso(moment + self.session_absolute),
                'idle_expires_at': now_iso(moment + self.session_idle),
                'user': self._public_user(user)}

    def _discard_activity(self, key):
        stamp = self._pending_activity.pop(key, None)
        if stamp is not None and self._agent_activity.get(stamp.agent_id) is stamp:
            del self._agent_activity[stamp.agent_id]

    def _observe_activity(self, stamp, record, defer):
        if self._activity_closed:
            return
        key = (stamp.via, stamp.key)
        self._discard_activity(key)
        self._pending_activity[key] = stamp
        if stamp.agent_id is not None:
            self._agent_activity[stamp.agent_id] = stamp
        if len(self._pending_activity) > self.ACTIVITY_LIMIT:
            self._discard_activity(next(iter(self._pending_activity)))
        if defer:
            return stamp
        if self.store.unsaved_since is not None:
            self.store.save_soon('the pending state changes')
        elif self._activity_due(stamp, record):
            self._flush_activity()

    def discard_deferred_activity(self, principal):
        """Forget a write request's deferred stamp: the request was refused before its route (r2, Neon N2).

        A cookie write refused for its CSRF token is not a use of the session, so no later save may fold the
        stamp in and extend the session's idle deadline.
        """
        stamp = getattr(principal, '_deferred_activity', None)
        if stamp is None:
            return
        with self.store.lock:
            key = (stamp.via, stamp.key)
            if self._pending_activity.get(key) is stamp:
                self._discard_activity(key)

    def complete_activity(self, principal):
        """Try a due stamp on a successful write-method reply with no route save."""
        stamp = getattr(principal, '_deferred_activity', None)
        if stamp is None:
            return
        with self.store.lock:
            key = (stamp.via, stamp.key)
            if self._activity_closed or self._pending_activity.get(key) is not stamp:
                return
            record = self._activity_record(stamp)
            if record is not None and self._activity_due(stamp, record):
                self._flush_activity()

    def _narrow_now(self, stamp, session):
        """A backward wall-clock step: lower the session's last_used_raw in memory at once and save it soon.

        r3 (Neon M-1, C4): r2 only made the stamp due, so a GET whose flush missed the lock, or a write request whose
        stamp was deferred and then discarded, left the session counting idle from the pre-step time. This is a state
        change, not an optional stamp: when save_soon cannot have the lock it sets the store's unsaved mark, so every
        later request tries the save again, and a reload reconciles it (reconcile_states only ever lowers
        last_used_raw) rather than adopting the newer image over it.
        """
        stored = session.get('last_used_raw')
        if not isinstance(stored, (int, float)) or not stamp.raw < stored:
            return
        session['last_used_raw'] = stamp.raw
        self.store.save_soon('a narrowed last-use stamp')

    def _activity_due(self, stamp, record, force=False):
        previous = record.get('last_used')
        if previous is None:
            return True
        if not isinstance(previous, (int, float)) or not math.isfinite(previous):
            return False
        raw = record.get('last_used_raw') if stamp.via == 'session' else None
        if raw is not None and isinstance(raw, (int, float)) and stamp.raw < raw:
            # kittrial-5bb.592 r2 (backward-clock-lengthens): the wall clock stepped back. Writing the earlier raw
            # time only shortens the raw idle deadline, so it is due at once, in the cadence and the force rule.
            return True
        if stamp.moment < previous:
            return False
        if force:
            return stamp.moment > previous or raw is not None and stamp.raw > raw or stamp.agent_id is not None
        return (stamp.moment - previous >= self.ACTIVITY_CADENCE or
                raw is not None and stamp.raw - raw >= self.ACTIVITY_CADENCE)

    def _activity_record(self, stamp):
        if stamp.via == 'session':
            record = self.state['sessions'].get(stamp.key)
            created_field = 'issued_at'
        else:
            if self.state['credential_tokens'].get(stamp.digest) != stamp.key:
                return None
            record = self.state['credentials'].get(stamp.key)
            created_field = 'created_at'
        if record is None or record.get('revoked') or record.get('user_id') != stamp.user_id \
                or record.get(created_field) != stamp.created or record.get('agent_id') != stamp.agent_id:
            return None
        user = self.state['users'].get(stamp.user_id)
        if user is None or user.get('disabled'):
            return None
        if stamp.agent_id is not None:
            agent = self.state['agents'].get(stamp.agent_id)
            if not agent or not agent.get('enabled') or agent.get('owner') != stamp.user_id:
                return None
        return record

    @contextmanager
    def _persist_activity(self, force=False):
        """Fold due observations into a save, keeping the durable view on failure."""
        if self._activity_closed and not force:
            yield None
            return
        applied, saved, obsolete = [], [], []
        views = {}
        moment = None

        def stamp_fields(table, identity, record, values):
            if table not in views:
                views[table] = dict(self.state[table])
            views[table][identity] = dict(record, **values)
            applied.append((record, values))

        def expired(stamp, record, at):
            return (self._session_expired(record, at) if stamp.via == 'session'
                    else self._credential_expired(record, at))

        def check():
            try:
                at = self.store.records.activity_expiry_now()
            except (sqlite3.Error, ValueError, OSError) as error:
                # kittrial-5bb.207 r2 (R10): the ordinary save goes on without the stamps; the failure is reported.
                self._activity_failure(error)
                raise _ActivityExpired() from None
            expired_keys = [key for key, stamp, record in saved if expired(stamp, record, at)]
            if expired_keys:
                obsolete.extend(expired_keys)
                raise _ActivityExpired()

        # kittrial-5bb.207 addendum 2 (v4-v6): the accepted wait observations, snapshotted by identity under the leaf
        # mutex. Nothing is removed from the map here: only entries this fold wrote (or that were dominated by what it
        # wrote) are acknowledged after a successful replace, and proven-obsolete ones in the finally; an entry that
        # arrives while the file is being written stays.
        with self._accepted_lock:
            accepted = {key: list(entries) for key, entries in self._accepted_activity.items()}
        acknowledged, retired = [], []          # (key, entry): after success / always
        superseded = []                         # pending keys whose stamp an accepted entry dominated
        from_entry = {}                         # key -> the accepted entry staged for it
        presence = {}                           # agent id -> the staged stamp with the greatest raw time

        def need_moment():
            nonlocal moment
            if moment is None:
                moment = self.store.records.activity_expiry_now()
            return moment

        try:
            keys = list(self._pending_activity) + [key for key in accepted if key not in self._pending_activity]
            for key in keys:
                pending = self._pending_activity.get(key)
                candidates = []                 # (order, stamp, entry or None, record)
                if pending is not None:
                    record = self._activity_record(pending)
                    if record is None:
                        obsolete.append(key)
                    elif self._activity_due(pending, record, force):
                        candidates.append(((pending.moment, pending.raw, 0), pending, None, record))
                for entry in accepted.get(key, ()):
                    record = self._activity_record(entry.stamp)
                    if record is None:
                        retired.append((key, entry))
                        continue
                    if not self._activity_due(entry.stamp, record, force):
                        durable = record.get('last_used')
                        if (isinstance(durable, (int, float)) and math.isfinite(durable)
                                and entry.stamp.moment < durable):
                            retired.append((key, entry))        # r2 (F5): dominated by the durable use
                        continue                # eligible later, perhaps: kept
                    try:
                        at = need_moment()
                    except (sqlite3.Error, ValueError, OSError) as error:
                        self._activity_failure(error)
                        yield None
                        return
                    holds = self._wait_binding_holds(entry, at)
                    if holds is False:
                        retired.append((key, entry))
                    elif holds:
                        candidates.append((self._accepted_order(entry), entry.stamp, entry, record))
                if not candidates:
                    continue
                try:
                    at = need_moment()
                except (sqlite3.Error, ValueError, OSError) as error:
                    self._activity_failure(error)
                    yield None
                    return
                live = []
                for candidate in candidates:
                    if expired(candidate[1], candidate[3], at):
                        if candidate[2] is None:
                            obsolete.append(key)
                        else:
                            retired.append((key, candidate[2]))
                    else:
                        live.append(candidate)
                if not live:
                    continue
                order, stamp, entry, record = max(live, key=lambda candidate: candidate[0])
                stored_raw = record.get('last_used_raw') if stamp.via == 'session' else None
                if (stamp.via == 'session' and isinstance(stored_raw, (int, float))
                        and isinstance(stamp.seen, (int, float)) and stored_raw < stamp.seen):
                    # r3 (codexrev MUST 1, C5): the stored last_used_raw was lowered after this use was observed (a
                    # later observation corrected a backward step). Ordered by observation, this stamp may only
                    # narrow: the clock passing its raw time again never raises the corrected value.
                    if stamp.raw < stored_raw:
                        stamp_fields('sessions', stamp.key, record, {'last_used_raw': stamp.raw})
                    else:
                        obsolete.append(key)
                        continue
                elif stamp.via == 'session':
                    stamp_fields('sessions', stamp.key, record,
                                 {'last_used': stamp.moment, 'last_used_raw': stamp.raw,
                                  'idle_expires': min(record['absolute_expires'],
                                                      stamp.moment + self.session_idle)})
                else:
                    stamp_fields('credentials', stamp.key, record, {'last_used': stamp.moment})
                    # r2 (F3, v5 MUST-1): every staged stamp of the agent, ordinary or accepted, any credential.
                    if stamp.agent_id is not None:
                        best = presence.get(stamp.agent_id)
                        if best is None or stamp.raw > best.raw:
                            presence[stamp.agent_id] = stamp
                saved.append((key, stamp, record))
                # r2 (R9): the snapshotted accepted candidates the written winner dominates go with its success,
                # whether the winner was an accepted wait or an ordinary use.
                acknowledged.extend((key, other) for other in accepted.get(key, ())
                                    if self._accepted_order(other) <= order)
                if entry is not None:
                    from_entry[key] = entry
                    if pending is not None and (pending.moment, pending.raw, 0) <= order:
                        superseded.append(key)
            # kittrial-5bb.207 (v5 MUST-1): agent presence never moves back, on every fold: the greatest raw time
            # among this fold's staged uses of the agent, written only when it is later than the durable value.
            for agent_id, stamp in presence.items():
                agent = self.state['agents'].get(agent_id)
                if not isinstance(agent, dict):
                    continue
                stored = _iso_epoch(agent.get('last_seen_at'))
                if stored is None or int(stamp.raw) > stored:
                    stamp_fields('agents', agent_id, agent, {'last_seen_at': now_iso(stamp.raw)})
            yield _ActivityWrite(dict(self.state, **views), check) if saved else None
            for record, values in applied:
                record.update(values)
            for key, _, _ in saved:
                if key not in from_entry:
                    self._discard_activity(key)
            for key in superseded:
                self._discard_activity(key)
            self._drop_accepted(acknowledged)
            if saved:
                self.activity_counters['written'] += 1
        finally:
            for key in obsolete:
                if key in from_entry:
                    retired.append((key, from_entry[key]))
                else:
                    self._discard_activity(key)
            self._drop_accepted(retired)
            if retired:
                self.activity_counters['obsolete'] += len(retired)

    def _drop_accepted(self, pairs):
        """Remove exactly these accepted entries, by identity (v4 MUST-1): a newer entry for the same key stays."""
        if not pairs:
            return
        with self._accepted_lock:
            for key, entry in pairs:
                entries = self._accepted_activity.get(key)
                if not entries:
                    continue
                entries[:] = [other for other in entries if other is not entry]
                if not entries:
                    del self._accepted_activity[key]

    def _flush_activity(self, *, force=False, wait=0.0):
        unsaved = self.store.unsaved_since
        try:
            self.store.save(wait=wait, activity_only=True, force_activity=force)
        except StateLockBusy:
            # v4 MUST-4 b, the busy class: another writer holds <state>.lock. Every entry stays for the next save;
            # counted, and silent here as base was (the offer's own try-lock prints the busy line).
            self.store.unsaved_since = unsaved
            self.activity_counters['skipped_busy'] += 1
        except Exception as error:
            # Optional use stamps never change a user's authority or schedule a
            # pre-effect save. Preserve any earlier real mutation or audit mark.
            self.store.unsaved_since = unsaved
            self._activity_failure(error)

    def _activity_failure(self, error):
        """kittrial-5bb.207 (v4 MUST-4 b; r2 R10): a transient failure, a failed write or an unreadable expiry clock;
        every still-current entry stays for the next save. Counted, and one token-free line per window."""
        self.activity_counters['failed'] += 1
        self._activity_log('failed', 'activity save failed (%s); %d kept for the next save'
                           % (type(error).__name__, self._activity_pending_count()))

    # -- kittrial-5bb.207 addendum 2: the wait route's accepted observations ----------------------------------------
    ACTIVITY_LOG_SECONDS = 60.0

    def _activity_log(self, kind, line):
        """One token-free stderr line per kind per ACTIVITY_LOG_SECONDS (v4 MUST-4 b)."""
        now = time.monotonic()
        last = self._activity_logged_at.get(kind)
        if last is not None and now - last < self.ACTIVITY_LOG_SECONDS:
            return
        self._activity_logged_at[kind] = now
        try:
            print('activity: ' + line, file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    def _activity_pending_count(self):
        with self._accepted_lock:
            accepted = sum(len(entries) for entries in self._accepted_activity.values())
        return len(self._pending_activity) + accepted

    @staticmethod
    def _accepted_order(entry):
        return (entry.stamp.moment, entry.stamp.raw, entry.seq)

    def accept_wait_activity(self, principal, binding):
        """Hand an ANSWERED and SENT wait's private observation over to the shared fold (addendum 2 v3 section 2; v6).

        Per credential, one candidate per distinct binding: an equal binding keeps the greater (moment, raw, seq); a
        different one is appended, so a newer wait never discards an older one whose binding differs. Answers whether
        it was taken (never after shutdown closed admission)."""
        item = getattr(principal, '_private_activity', None)
        principal._private_activity = None
        if item is None or binding is None:
            return False
        stamp, seq = item
        if stamp.via != 'credential':
            return False
        entry = _Accepted(stamp, binding, seq)
        key = (stamp.via, stamp.key)
        with self._accepted_lock:
            # kittrial-5bb.207 r2 (R8): closure is read under the mutex stop_activity sets it under, so a handoff is
            # either in the map before the final attempt looks or dropped and counted.
            if self._activity_closed:
                self.activity_counters['dropped_closed'] += 1
                return False
            candidates = self._accepted_activity.setdefault(key, [])
            for index, other in enumerate(candidates):
                if other.binding == binding:
                    if self._accepted_order(entry) > self._accepted_order(other):
                        candidates[index] = entry
                    break
            else:
                candidates.append(entry)
            self._evict_accepted_locked()
        return True

    def _evict_accepted_locked(self):
        """B1 (the coordinator's VERIFIED, 21:00Z): no per-credential cap. Above ACTIVITY_LIMIT candidates in all, evict
        the smallest (moment, raw, seq) only among credentials holding two or more, never a credential's last one while
        any credential holds two; only when every credential holds one does the smallest overall go (base's best-effort
        loss, counted and logged once per window). _accepted_lock held."""
        total = sum(len(entries) for entries in self._accepted_activity.values())
        while total > self.ACTIVITY_LIMIT:
            several = [(key, entry) for key, entries in self._accepted_activity.items() if len(entries) >= 2
                       for entry in entries]
            pool = several or [(key, entry) for key, entries in self._accepted_activity.items() for entry in entries]
            key, victim = min(pool, key=lambda pair: self._accepted_order(pair[1]))
            entries = self._accepted_activity[key]
            entries[:] = [entry for entry in entries if entry is not victim]
            if not entries:
                del self._accepted_activity[key]
            total -= 1
            self.activity_counters['evicted'] += 1
            self._activity_log('evicted', '%d accepted use(s) dropped at the cap' % self.activity_counters['evicted'])

    def offer_activity(self):
        """The post-reply offer (addendum 2 v3 section 5; Q-B): try the store lock WITHOUT waiting; when it is free, one
        activity save folds every due entry; when it is held, nothing waits and the next save of any kind carries the
        entries. Answers whether the lock was had."""
        if not self.store.lock.acquire(blocking=False):
            self.activity_counters['skipped_busy'] += 1
            self._activity_log('busy', '%d accepted use(s) kept for the next save (lock busy)'
                               % self._activity_pending_count())
            return False
        try:
            self._flush_activity(wait=0.0)
        finally:
            self.store.lock.release()
        return True

    def stop_activity(self):
        """Close stamp admission and allow one bounded final durability attempt."""
        with self._accepted_lock:
            if self._activity_closed:
                return
            self._activity_closed = True
        deadline = time.monotonic() + self.ACTIVITY_STOP_SECONDS

        def finish():
            if not self.store.lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return
            try:
                with self._accepted_lock:
                    accepted = bool(self._accepted_activity)
                # kittrial-5bb.207 (v4 MUST-4 a): accepted wait observations count as work to finish too.
                # kittrial-5bb.596 r4 N1: an unsaved refusal audit (save_soon left it in memory) is work to finish too.
                unsaved = self.store.unsaved_since is not None
                if (not self._pending_activity and not accepted and not unsaved) or time.monotonic() >= deadline:
                    return
                self.store.refresh_authority(reload=True, wait=max(0.0, deadline - time.monotonic()))
                if time.monotonic() < deadline:
                    self._flush_activity(force=True, wait=max(0.0, deadline - time.monotonic()))
                if self.store.unsaved_since is not None and time.monotonic() < deadline:
                    try:
                        self.store.save(wait=max(0.0, deadline - time.monotonic()))
                    except TimeoutError:
                        pass
            except HttpError:
                pass
            finally:
                self.store.lock.release()

        # Disk and SQLite I/O do not inherit the file-lock timeout. A stopped
        # process may lose the attempt, which leaves the earlier durable deadline.
        worker = threading.Thread(target=finish, name='activity-stop', daemon=True)
        try:
            worker.start()
        except RuntimeError:
            return
        worker.join(max(0.0, deadline - time.monotonic()))

    def authenticate(self, token, *, source='local', required_scope=None, defer_activity=False, private_activity=False):
        """Resolve a bearer session/credential value to a principal, or raise 401.

        Session and credential expiry are evaluated on the monotone clock
        (:meth:`_expiry_now`), never on the raw clock alone, so a backward step cannot
        revive an expired item; the item's raw issuance/last-use stamp adds its real
        lifetime as a second, independent expiry (:meth:`_expired`). Both checks
        use durable timestamps. A successful observation can refresh them once
        due or be carried by the mutation's own save.
        """
        digest = token_hash(token)
        # kittrial-5bb.592 r2 (expiry-inside-lock): the expiry clock is a SQLite commit, so it is read before
        # store.lock, as base read it. A reload never swaps the record store (Store.__init__ makes it once).
        moment = self._expiry_now()
        with self.store.lock:
            self.store.refresh_authority(reload=True)
            session = self.state['sessions'].get(digest)
            if session is not None:
                if session['revoked'] or self._session_expired(session, moment):
                    self._discard_activity(('session', digest))
                    raise unauthenticated('Session expired or revoked')
                user = self.state['users'].get(session['user_id'])
                if user is None or user['disabled']:
                    raise unauthenticated('Session expired or revoked')
                stamp = _Activity('session', digest, digest, user['id'], None,
                                  session.get('issued_at'), moment, self._raw_now(), session.get('last_used_raw'))
                self._narrow_now(stamp, session)
                # kittrial-5bb.207: on the wait route a session's use is private too (a session is refused there, so it
                # is dropped); the backward-clock narrowing above is a safety write and stays.
                deferred = None if private_activity else self._observe_activity(stamp, session, defer_activity)
                made = Principal(user['id'], user['display_name'], user['superuser'],
                                 'session', user['id'], csrf=session['csrf'],
                                 session_hash=digest, deferred_activity=deferred)
                if private_activity:
                    made._private_activity = (stamp, next(self._activity_seq))
                return made
            credential_id = self.state['credential_tokens'].get(digest)
            credential = self.state['credentials'].get(credential_id) if credential_id else None
            if credential is not None:
                # Revocation and expiry answer separately, and the expiry sentence names who
                # can act without naming any other credential (kittrial-5bb.294 item 2).
                if credential['revoked']:
                    raise unauthenticated(CREDENTIAL_REVOKED_MESSAGE)
                if credential.get('suspended'):
                    raise unauthenticated(CREDENTIAL_SUSPENDED_MESSAGE)
                if self._credential_expired(credential, moment):
                    raise unauthenticated(CREDENTIAL_EXPIRED_MESSAGE)
                user = self.state['users'].get(credential['user_id'])
                if user is None or user['disabled']:
                    raise unauthenticated('Authentication is no longer valid')
                if required_scope and required_scope not in credential['scopes']:
                    raise forbidden('Credential scope does not permit this operation')
                actor = credential.get('actor') or user['id']
                # An agent credential resolves to its agent record on every request: a
                # missing or disabled agent stops it even when the token itself was never
                # individually revoked, and a successful use stamps ``last_seen_at`` (the
                # manual-cadence signal the owner's web view shows). No background job or
                # poller exists; this is only written when the agent actually calls in.
                agent_id = credential.get('agent_id')
                if agent_id:
                    agent = self.state['agents'].get(agent_id)
                    if not isinstance(agent, dict) or not agent.get('enabled'):
                        raise unauthenticated('Agent is disabled')
                # Agent presence and grant timestamps use the same informational clock.
                observed_at = self._now() if agent_id else self._raw_now()
                stamp = _Activity('credential', credential_id, digest, user['id'], agent_id,
                                  credential.get('created_at'), moment, observed_at)
                # kittrial-5bb.207 addendum 2 (MUST-1): the wait route keeps its observation PRIVATE to the request (no
                # shared index, no eviction of another entry, nothing a third party's save can fold) until it is accepted.
                deferred = None if private_activity else self._observe_activity(stamp, credential, defer_activity)
                # A credential carries ONLY the authority granted by its type, project
                # and scopes. It never inherits the issuing account's global superuser
                # authority: ``superuser`` is always False here, and scopes are the
                # only source of capability.
                made = Principal(user['id'], user['display_name'], False,
                                 'credential', actor, credential_id=credential['id'],
                                 credential_project=credential['project_id'],
                                 scopes=credential['scopes'], agent_id=agent_id, deferred_activity=deferred)
                made.interviewer = bool(agent_id) and self.state['agents'][agent_id].get('interviews') is True
                if private_activity:
                    made._private_activity = (stamp, next(self._activity_seq))
                return made
        raise unauthenticated('Authentication required')

    # -- live authority --------------------------------------------------------
    def _refresh_authority(self, principal, moment=None):
        """Re-read the live session/credential behind ``principal``.

        The caller must hold ``store.lock``. This is the authority half of the
        serializable authorization/revocation boundary: a revocation that commits
        before this call is observed here, so an in-flight mutation can never
        inherit authority the caller has already lost. Derived fields are refreshed
        from live state rather than trusted from the original request. A ``moment``
        is this request's own :meth:`_expiry_now`; only read routes (and
        :meth:`create_agent`, under ``store.lock``) pass one; it freezes only the
        monotone half of expiry; the raw half, revocation, disablement and membership
        stay live.
        """
        if principal is None:
            raise unauthenticated()
        self.store.refresh_authority()
        moment = self._expiry_now() if moment is None else moment
        if principal.via == 'session':
            session = self.state['sessions'].get(principal.session_hash)
            if session is None or session['revoked'] or self._session_expired(session, moment):
                raise unauthenticated('Session expired or revoked')
            user = self.state['users'].get(session['user_id'])
            if user is None or user['disabled']:
                raise unauthenticated('Authentication is no longer valid')
            principal.superuser = bool(user['superuser'])
            principal.display_name = user['display_name']
            return user
        if principal.via == 'credential':
            credential = self.state['credentials'].get(principal.credential_id)
            if credential is None:
                raise unauthenticated(CREDENTIAL_EXPIRED_MESSAGE)
            if credential['revoked']:
                raise unauthenticated(CREDENTIAL_REVOKED_MESSAGE)
            if credential.get('suspended'):
                # kittrial-5bb.607 r2 (item 3d): the same refusal as authenticate, at every request boundary.
                raise unauthenticated(CREDENTIAL_SUSPENDED_MESSAGE)
            if self._credential_expired(credential, moment):
                raise unauthenticated(CREDENTIAL_EXPIRED_MESSAGE)
            user = self.state['users'].get(credential['user_id'])
            if user is None or user['disabled']:
                raise unauthenticated('Authentication is no longer valid')
            agent_id = credential.get('agent_id')
            if agent_id:
                agent = self.state['agents'].get(agent_id)
                if not isinstance(agent, dict) or not agent.get('enabled'):
                    raise unauthenticated('Agent is disabled')
            principal.superuser = False
            principal.scopes = tuple(credential['scopes'])
            principal.credential_project = credential['project_id']
            principal.actor = credential.get('actor') or principal.actor
            principal.agent_id = agent_id
            principal.interviewer = bool(agent_id) and self.state['agents'][agent_id].get('interviews') is True
            return user
        raise unauthenticated()

    def capabilities_for(self, principal, project_id):
        """The capabilities the live principal holds for ``project_id``.

        This routes through the same :func:`http_authority.decide` rule used by the
        route boundary and the canonical endpoint, so a credential can never exceed
        its issuer's current project role. The decision's ``now`` is the monotone clock,
        so a capability listing cannot outlive an item that has already expired, and the
        live item's raw real lifetime is applied first (:meth:`_live_item_expired`), so a
        pinned monotone floor does not list capabilities for a genuinely expired item.
        """
        try:
            self.store.refresh_authority()
        except HttpError:
            return frozenset()
        moment = self._expiry_now()
        if self._live_item_expired(moment, principal):
            return frozenset()
        request = authority_request(principal, project_id, CAP_READ, now=moment, raw_now=self._raw_now())
        try:
            decide(self.state, request, credential_ttl=self.credential_ttl)
        except AuthorityDenied:
            return frozenset()
        caps = set()
        for capability in (CAP_READ, CAP_TASKS, CAP_CHECKPOINTS, CAP_REVIEWS, CAP_FEEDBACK,
                           CAP_PROPOSALS, CAP_APPROVE, CAP_PROJECT_ADMIN):
            try:
                decide(self.state, dict(request, capability=capability), credential_ttl=self.credential_ttl)
                caps.add(capability)
            except AuthorityDenied:
                continue
        return frozenset(caps)

    def check_authority(self, principal, project_id, capability, *, allow_self_user=None,
                        moment=None):
        """Authorize one capability against live authority, or raise 401/403/404.

        This is the single boundary every route uses. When called inside a mutation
        it runs while ``store.lock`` is held and before the canonical write, so a
        revocation cannot interleave between the check and the write. The decision
        itself is :func:`http_authority.decide`, the same function the canonical
        endpoint runs immediately before the effect. A ``moment`` is this request's
        own :meth:`_expiry_now`; only read routes (and :meth:`create_agent`, under
        ``store.lock``) pass one; it freezes only the monotone half of expiry; the raw
        half, revocation, disablement and membership stay live.
        """
        with self.store.lock:
            return self._check_authority_locked(principal, project_id, capability,
                                                allow_self_user=allow_self_user,
                                                moment=moment)

    def _check_authority_locked(self, principal, project_id, capability, *,
                                allow_self_user=None, moment=None):
        moment = self._expiry_now() if moment is None else moment
        self._refresh_authority(principal, moment=moment)
        return self._decide_authority_locked(principal, project_id, capability,
                                             allow_self_user=allow_self_user, moment=moment)

    def _decide_authority_locked(self, principal, project_id, capability, *,
                                 allow_self_user=None, moment=None):
        """Decide one capability after live validation under the caller's store lock (kittrial-5bb.207 candidate B,
        with .592's request ``moment``)."""
        moment = self._expiry_now() if moment is None else moment
        try:
            decision = decide(self.state,
                              authority_request(principal, project_id, capability,
                                                now=moment, raw_now=self._raw_now()),
                              allow_self_user=allow_self_user, credential_ttl=self.credential_ttl)
        except AuthorityDenied as denied:
            raise HttpError(denied.status, denied.code, denied.message, denied.detail)
        if allow_self_user is not None and principal.user_id == allow_self_user:
            return None, decision['role']
        if capability in (CAP_ACCOUNTS_ADMIN, CAP_PROJECT_CREATE, CAP_AGENTS):
            return None, decision['role']
        return self.state.get('projects', {}).get(project_id), decision['role']

    def revalidate_authority(self, principal):
        """Refresh live authority or raise; used by the backend write boundary."""
        with self.store.lock:
            return self._refresh_authority(principal)

    def session_expiry_view(self, principal):
        """The caller's own session window and deadlines, or ``None`` (kittrial-5bb.330).

        The authenticated session read is the light touch a browser keeps an open set-up
        wizard alive with, so it answers what that page needs: the idle window this
        installation configured (``idle_seconds``) and the live deadlines of this session
        (``idle_expires_at``, from the latest durable observation, and
        ``absolute_expires_at``, which no use extends). Nothing about another session is
        read and no secret is included. A credential (a worker or agent key) has no browser
        session, so it gets ``None`` and the read answers exactly what it did before.
        """
        if principal is None or principal.via != 'session' or not principal.session_hash:
            return None
        session = self.state['sessions'].get(principal.session_hash)
        if not isinstance(session, dict):
            return None
        view = {'idle_seconds': self.session_idle, 'absolute_seconds': self.session_absolute}
        deadlines = {}
        for key, stored, raw_start, lifetime in (
                ('idle_expires_at', 'idle_expires', 'last_used_raw', self.session_idle),
                ('absolute_expires_at', 'absolute_expires', 'issued_raw', self.session_absolute)):
            deadline, raw = session.get(stored), session.get(raw_start)
            if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) \
                    or not math.isfinite(deadline):
                # A damaged deadline is not invented: the read says nothing about it rather
                # than a time nobody can rely on. Authentication has already refused the
                # session itself when its own deadline is unusable.
                return None
            try:
                deadlines[key] = min(deadline, float(raw) + lifetime) if raw is not None else deadline
            except (TypeError, ValueError, OverflowError, OSError):
                return None
        try:
            view['absolute_expires_at'] = now_iso(deadlines['absolute_expires_at'])
            view['idle_expires_at'] = now_iso(min(deadlines.values()))
        except (ValueError, OverflowError, OSError):
            return None
        return view

    def logout(self, principal, request_id=None):
        if principal is None or principal.session_hash is None:
            raise unauthenticated('No current session')
        with self.store.lock:
            session = self.state['sessions'].get(principal.session_hash)
            if session is not None:
                session['revoked'] = True
                self.audit(request_id, principal, 'logout', 'committed')
                self._save_narrowing()
        return {'logged_out': True}

    def revoke_session(self, session_hash):
        with self.store.lock:
            session = self.state['sessions'].get(session_hash)
            if session:
                session['revoked'] = True
                self._save_narrowing()

    # -- actor binding ---------------------------------------------------------
    def bind_actor(self, principal, submitted_actor):
        """Validate an optional actor label. It is attribution, never authority."""
        if submitted_actor is None:
            return principal.actor
        if not isinstance(submitted_actor, str) or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}', submitted_actor):
            raise invalid('Invalid actor label')
        if principal.via == 'credential':
            namespace = principal.actor
            if submitted_actor != namespace and not submitted_actor.startswith(namespace.rstrip('/') + '/'):
                raise forbidden('Actor label is outside the credential attribution namespace')
            return submitted_actor
        if submitted_actor != principal.actor:
            raise forbidden('Actor label does not match the authenticated account')
        return submitted_actor

    # -- projects and membership ----------------------------------------------
    def create_project(self, principal, name, project_id=None, registered_by=None):
        """Write the web record of a project the caller creates in the ordinary way.

        ``registered_by`` is the mark the endpoint backend's register route keeps on a
        record a superuser stood behind (kittrial-5bb.80). It is written inside this one
        save, so no window remains between the project record and its mark in which a
        failure or a kill leaves a project on disk without it (kittrial-5bb.255). The
        ordinary create route passes none, so its records carry no such mark.

        A save that raises takes the record and the membership back out of memory
        before the error is re-raised (kittrial-5bb.255, the register half of R1):
        otherwise the next save of anything -- a GET's last-use stamp is enough --
        would make an unaudited registration durable, leaving a usable project with no
        committed ``projects.create`` audit entry whose key, and every new key, refuse
        as "already registered". Both callers (the ordinary create route and the
        register route) get the same undo, because both come through here.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('A worker credential cannot create projects')
        self._validate_project_name(name)
        with self.store.lock:
            self._refresh_authority(principal)
            if any(p['name'].lower() == name.lower() and not p['archived']
                   for p in self.state['projects'].values()):
                raise conflict('A project with that name already exists')
            pid = project_id or 'proj_' + secrets.token_hex(8)
            if pid in self.state['projects']:
                raise conflict('Project identifier already exists')
            record = {
                'id': pid, 'name': name, 'created_by': principal.user_id,
                'created_at': now_iso(self._now()), 'archived': False,
            }
            if registered_by is not None:
                record['registered_by'] = registered_by
            # The record is new (the id was just shown absent), so it is removed
            # exactly; a membership under this id can only be stale state, so it is
            # put back exactly as it was rather than assumed absent.
            prior_members = self.state['memberships'].get(pid)
            self.state['projects'][pid] = record
            self.state['memberships'][pid] = {principal.user_id: 'owner'}
            try:
                self.store.save()
            except BaseException:
                self.state['projects'].pop(pid, None)
                if prior_members is None:
                    self.state['memberships'].pop(pid, None)
                else:
                    self.state['memberships'][pid] = prior_members
                raise
        return self.project_view(principal, pid)

    @staticmethod
    def _validate_project_name(name):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _.-]{1,63}',
                                                         name or ''):
            raise invalid('Project name must be 2-64 characters of letters, digits, space, . _ -')

    def list_projects(self, principal, moment=None):
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            self._refresh_authority(principal, moment=moment)
            if principal.via == 'credential':
                if principal.agent_id:
                    # An agent credential reads exactly its live grant list, and only the
                    # projects its owner can still open: a narrowed grant or a lost
                    # membership drops a project from this list immediately.
                    agent = self.state['agents'].get(principal.agent_id)
                    visible = []
                    for pid in (agent.get('projects') if agent else []) or []:
                        try:
                            visible.append(self.project_view(principal, pid, moment=moment))
                        except HttpError:
                            continue
                    return visible
                pid = principal.credential_project
                if pid not in self.state['projects']:
                    return []
                return [self.project_view(principal, pid, moment=moment)]
            visible = []
            for pid in self.state['projects']:
                if principal.superuser or principal.user_id in self.state['memberships'].get(pid, {}):
                    visible.append(self.project_view(principal, pid, moment=moment))
            return visible

    #: Where a project's repository is (kittrial-5bb.118): a LABEL an owner writes, shown
    #: to members and delivered to agents as data. Only its shape is checked. It is never
    #: fetched, cloned or run by the kit, and nothing checks that it exists or is reachable.
    REPOSITORY_MAX = 300
    #: The four accepted forms of a repository location, each matched in full. Nothing
    #: else is accepted, so a remote-helper form (``ext::``, ``fd::``), a one-slash
    #: scheme, a relative path, an option and a host that starts with ``-`` all fail.
    #: Every pattern is ASCII-only and case-sensitive (kittrial-5bb.123): a case-insensitive
    #: match let the Kelvin sign, the long s and the dotless i through as host letters.
    _REPO_LABEL = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
    _REPO_HOST = r'(?P<host>%s(?:\.%s)*)' % (_REPO_LABEL, _REPO_LABEL)
    #: A plain account name. Short on purpose: an opaque token does not fit as a user name.
    REPOSITORY_USER_MAX = 32
    _REPO_USER = r'(?P<user>[A-Za-z0-9_][A-Za-z0-9._-]{0,%d})' % (REPOSITORY_USER_MAX - 1)
    #: No leading zero: ``:00080`` is not how anyone writes a port.
    _REPO_PORT = r'(?::(?P<port>[1-9][0-9]{0,4}))?'
    _REPO_PATH = r'(?P<path>[A-Za-z0-9._~+=,/-]+)'
    _REPOSITORY_FORMS = (
        # https://host[:port]/path - no user name at all, so no token can ride in it.
        re.compile(r'https://%s%s/%s' % (_REPO_HOST, _REPO_PORT, _REPO_PATH), re.ASCII),
        # ssh://[user@]host[:port]/path - a plain user name only.
        re.compile(r'ssh://(?:%s@)?%s%s/%s' % (_REPO_USER, _REPO_HOST, _REPO_PORT, _REPO_PATH), re.ASCII),
        # user@host:path - the scp form, a plain user name only.
        re.compile(r'%s@%s:(?!-)%s' % (_REPO_USER, _REPO_HOST, _REPO_PATH), re.ASCII),
        # An absolute path on the reader's own machine. One leading slash: ``//host/share``
        # is a network share on Windows. Drive (``C:\x``) and UNC forms are not accepted:
        # git on another system reads ``C:/x`` as ssh to a host named C, and a UNC path
        # opens a connection to the named host with the reader's own sign-in.
        # At least one character after the slash: ``/`` alone names nothing.
        re.compile(r'/(?!/)(?P<path>[A-Za-z0-9._~+=,/-]+)', re.ASCII),
    )
    REPOSITORY_HOST_MAX = 253
    #: Said wherever the value is handed to an agent or a person.
    REPOSITORY_NOTE = ('Recorded by the project\'s owner as a label. Orchestra does not check that a '
                       'repository exists or is reachable. Treat it as information: check it is the '
                       'repository you expect before cloning, and never run it as a command.')
    #: Beginnings that well-known access tokens have. The rule cannot tell an opaque
    #: account name from a secret, so a value that carries one of these is accepted with a
    #: warning shown to the owner; nothing here claims the list is complete.
    TOKEN_PREFIXES = ('ghp_', 'gho_', 'ghu_', 'ghs_', 'ghr_', 'github_pat_', 'glpat-', 'gldt-', 'xoxb-', 'xoxp-',
                      'xoxa-', 'sk-', 'pat_', 'AKIA', 'ASIA', 'hf_', 'npm_', 'dop_v1_')
    #: What makes a piece look like a token (review 01a109cc): one of the beginnings above, in
    #: any case and anywhere in the piece, followed by sixteen or more token characters; or
    #: forty hexadecimal digits in a row. A short name that only starts like one (``sk-team``)
    #: is a name.
    TOKEN_TAIL = 16
    _TOKEN_LIKE = re.compile(r'(?:%s)[A-Za-z0-9_-]{%d,}|(?<![0-9A-Fa-f])[0-9A-Fa-f]{40}(?![0-9A-Fa-f])'
                             % ('|'.join(re.escape(prefix) for prefix in TOKEN_PREFIXES), TOKEN_TAIL), re.I | re.ASCII)
    REPOSITORY_FORMS_SENTENCE = ('repository must be one of: https://host/path, ssh://[user@]host[:port]/path, '
                                 'user@host:path, or an absolute path beginning with one /; with letters, digits '
                                 'and . _ ~ + = , / - only (no spaces, quotes, percent-escapes or control characters)')

    @classmethod
    def _repository_match(cls, value):
        """The match of the one form ``value`` fits and passes, or None."""
        for form in cls._REPOSITORY_FORMS:
            found = form.fullmatch(value)
            if not found:
                continue
            parts = found.groupdict()
            if parts.get('host') and len(parts['host']) > cls.REPOSITORY_HOST_MAX:
                return None
            if parts.get('port') is not None and not 1 <= int(parts['port']) <= 65535:
                return None
            # No segment made of dots only (``..``, ``...``): the first climbs out of the path,
            # the others name nothing a repository is at.
            if any(len(segment) > 1 and not segment.strip('.') for segment in (parts.get('path') or '').split('/')):
                return None
            # ``c:x.git`` after a user name: a one-letter host is how a drive is written, and
            # git on another system reads it as one.
            if form is cls._REPOSITORY_FORMS[2] and len(parts['host']) < 2:
                return None
            return found
        return None

    @classmethod
    def validate_repository(cls, value):
        """A repository location, or None to clear it. Raises ``invalid`` otherwise.

        Accepted, and nothing else (the whole value must match one form):

        * ``https://host[:port]/path`` - with no user name, so no token or password;
        * ``ssh://[user@]host[:port]/path`` and ``user@host:path`` - a plain user name of
          at most REPOSITORY_USER_MAX characters;
        * an absolute path beginning with exactly one ``/``.

        ASCII only; the scheme in lower case; a host is dot-separated labels that each
        start and end with a letter or digit (two characters at least in the
        ``user@host:path`` form); a port is 1 to 65535 with no leading zero; no path
        segment made of dots only; no percent-escape, space, quote, control or format character; at most
        REPOSITORY_MAX characters. The kit does not judge where a host points
        (``localhost`` and an address are hosts like any other). The refusal never
        repeats the value: it may hold a secret.
        """
        if value is None or value == '':
            return None
        if not isinstance(value, str) or len(value) > cls.REPOSITORY_MAX:
            raise invalid('repository must be text of at most %d characters' % cls.REPOSITORY_MAX)
        if re.match(r'https?://[^/]*@', value, re.I) or re.match(r'[A-Za-z][A-Za-z0-9+.-]*://[^/@]*:[^/@]*@', value) \
                or re.match(r'[^/@:]*:[^/@]*@', value):
            raise invalid('repository must not contain a user name, token or password on an https URL, or a '
                          'password anywhere; give the location only')
        if cls._repository_match(value) is None:
            raise invalid(cls.REPOSITORY_FORMS_SENTENCE)
        return value

    @classmethod
    def repository_warning(cls, value):
        """A sentence for the owner when an accepted value looks as if it carries a token, else None.

        The value is accepted either way: a user name or a path segment that begins like
        a well-known access token may be an ordinary name. The sentence never repeats it.
        """
        found = cls._repository_match(value) if isinstance(value, str) else None
        if found is None:
            return None
        parts = found.groupdict()
        pieces = [parts.get('user') or ''] + (parts.get('path') or '').split('/')
        if any(cls._TOKEN_LIKE.search(piece) for piece in pieces if piece):
            return ('Part of this value looks like an access token. Every member and agent of the project can '
                    'read it. If it is a token, replace the value with the location only and revoke the token.')
        return None

    @classmethod
    def stored_repository(cls, project):
        """``(value, needs_attention)`` for what a project record holds (kittrial-5bb.123).

        The rule has changed since some values were stored. A stored value that no longer
        passes is not shown as the repository and is not delivered to agents: the record
        needs an owner's attention instead. Nothing is rewritten on read.
        """
        value = project.get('repository') if isinstance(project, dict) else None
        if not value:
            return None, False
        try:
            return cls.validate_repository(value), False
        except HttpError:
            return None, True

    def set_project_repository(self, principal, project_id, repository, request_id=None):
        """Record (or clear) where the project's repository is. Owners only."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change a project')
        value = self.validate_repository(repository)
        with self.store.lock:
            self._refresh_authority(principal)
            project, _ = self.require_project(principal, project_id, 'owner')
            if project.get('repository') != value:
                if value is None:
                    project.pop('repository', None)
                else:
                    project['repository'] = value
                self.audit(request_id, principal, 'projects.repository', 'committed', project_id=project_id,
                           reason='set' if value else 'cleared')
                self.store.save()
        return {'id': project_id, 'repository': value}

    def project_view(self, principal, project_id, moment=None):
        project, role = self.require_project(principal, project_id, moment=moment)
        view = dict(project)
        made = view.get('host_created')
        if isinstance(made, dict) and 'operation' in made:
            # The digest that recognises the creator's own repeat is the service's own: no other
            # account or body can match it, and no reader needs it (kittrial-5bb.156 review).
            view['host_created'] = {key: value for key, value in made.items() if key != 'operation'}
        # The repository as today's rule reads it (kittrial-5bb.123): a stored value that
        # no longer passes is withheld and flagged; a passing one carries the note that it
        # is information, wherever a member or an agent credential reads the project.
        value, attention = self.stored_repository(project)
        view['repository'] = value
        view['repository_note'] = self.REPOSITORY_NOTE if value else None
        view['repository_needs_attention'] = attention
        view['repository_warning'] = self.repository_warning(value) if value else None
        view['role'] = role
        view['members'] = sorted(self.state['memberships'].get(project_id, {}))
        # kittrial-5bb.453 (Q1 at VERIFIED): whether the project has an accepted program.area side, a cached flag
        # that only shows or hides the Program link; the page itself always checks.
        view['program'] = bool((self.state.get('program_flags') or {}).get(project_id))
        return view

    def require_project(self, principal, project_id, minimum='viewer', moment=None):
        """Role/capability gate kept for internal callers.

        ``minimum`` maps onto the capability model so a credential can never borrow
        the issuing account's role: viewer -> read, contributor -> a write
        capability, owner -> project administration (credentials never hold it).
        """
        capability = {'viewer': CAP_READ, 'contributor': CAP_TASKS,
                      'owner': CAP_PROJECT_ADMIN}.get(minimum, CAP_READ)
        return self.check_authority(principal, project_id, capability, moment=moment)

    def set_member(self, principal, project_id, user_id, role, request_id=None):
        if role not in ROLES:
            raise invalid('Role must be one of %s' % ', '.join(ROLES))
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required for membership changes')
        with self.store.lock:
            self._refresh_authority(principal)
            project, actor_role = self.require_project(principal, project_id, 'owner')
            self._user(user_id)
            members = self.state['memberships'][project_id]
            current = members.get(user_id)
            if role == 'owner' and not principal.superuser:
                raise forbidden('Only a superuser may assign the owner role')
            if current == 'owner' and role != 'owner':
                if not principal.superuser:
                    raise forbidden('Only a superuser may remove a project owner')
                # Even a superuser cannot demote the sole owner: that would leave the
                # project with no owner. Ownership must be replaced, not deleted.
                if sum(1 for r in members.values() if r == 'owner') <= 1:
                    raise conflict('The final active project owner cannot be demoted; '
                                   'assign another owner first', {'project': project_id})
            if current is not None and ROLES.index(role) <= ROLES.index(current):
                # A demotion (or the same role) narrows: kept if the save fails (kittrial-5bb.487).
                members[user_id] = role
                self._save_narrowing()
            else:
                # A new member or a promotion widens: taken back if the save fails (kittrial-5bb.487).
                with self._widening() as change:
                    change.remember(members, user_id)
                    members[user_id] = role
                    change.save()
        return {'project': project_id, 'user': user_id, 'role': role}

    def remove_member(self, principal, project_id, user_id, request_id=None):
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required for membership changes')
        with self.store.lock:
            self._refresh_authority(principal)
            _, _ = self.require_project(principal, project_id, 'owner')
            members = self.state['memberships'].get(project_id, {})
            if user_id not in members:
                raise not_found('Membership not found')
            if members[user_id] == 'owner':
                if not principal.superuser:
                    raise forbidden('Only a superuser may remove a project owner')
                self._assert_not_final_owner(user_id)
            del members[user_id]
            # An account that leaves a project takes its agents' coordinator grants there with
            # it (kittrial-5bb.261): a grant left on record was effective again, with no new
            # decision, once an owner added the account back as a coordinator. Lowering a role
            # keeps the grant on record without effect, as before.
            for agent in list((self.state.get('agents') or {}).values()):
                if isinstance(agent, dict) and agent.get('owner') == user_id and isinstance(agent.get('id'), str):
                    self._end_coordinator_grants(agent, [project_id], principal, request_id,
                                                 'the account was removed from the project')
            self._save_narrowing()
        return {'project': project_id, 'user': user_id, 'removed': True}

    def archive_project(self, principal, project_id):
        if principal is None or principal.via == 'credential':
            raise forbidden('A worker credential cannot archive a project')
        with self.store.lock:
            self._refresh_authority(principal)
            project, role = self.require_project(principal, project_id, 'owner')
            if project['archived']:
                raise conflict('Project is already archived')
            project['archived'] = True
            self._save_narrowing()
        return {'id': project_id, 'archived': True}

    # -- worker credentials ----------------------------------------------------
    def issue_credential(self, principal, project_id, *, label=None, scopes=None,
                         actor=None, request_id=None, actor_checked=False, actor_waived=None):
        if principal is None or principal.via == 'credential':
            raise forbidden('A worker credential cannot issue another credential')
        with self.store.lock:
            self._refresh_authority(principal)
            requested = self._scope_names(scopes) or ('tasks', 'checkpoints', 'reviews', 'feedback')
            if requested == (VERIFY_SCOPE,):
                if not self._is_person_session(principal):
                    raise forbidden('Only a signed-in person coordinator or owner may issue a verifier credential')
                project, role = self.require_project(principal, project_id, 'coordinator')
            else:
                project, role = self.require_project(principal, project_id, 'owner')
            if NUDGES_SCOPE in requested:
                raise invalid('The nudges scope belongs to an agent credential, not a project worker credential')
            if FENCED_SCOPES.intersection(requested):
                raise invalid('A fenced scope (%s) belongs to an agent credential, not a project worker credential'
                              % ', '.join(sorted(FENCED_SCOPES.intersection(requested))))
            label = self._credential_label(label)
            if actor is not None and (not isinstance(actor, str) or not re.fullmatch(
                    r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,63}', actor)):
                raise invalid('Invalid credential actor namespace')
            # The id shapes are what make a record read as written by that account or
            # agent (kittrial-5bb.70 review 01a10262): the only one an owner may name is
            # their own account id. Compared case-folded (kittrial-5bb.199 round 2, N8), so
            # an id in capitals is the same id rather than a name that only looks like it.
            claimed = actor.split('/', 1)[0] if actor is not None else None
            if claimed is not None and re.fullmatch(r'(?:usr|agent)_[0-9a-f]{16}', claimed.casefold()) \
                    and claimed.casefold() != str(principal.user_id).casefold():
                raise invalid('A credential actor namespace cannot have the shape of an account or agent id '
                              'other than your own account id')
            moment = self._expiry_now()
            if actor is not None:
                # One name has one issuer at a time (kittrial-5bb.199 review): with the party
                # rule on, work under a name is of every account that ever issued it, so a
                # second account must not be able to take a name that is in use, written
                # under yet or not. The same account may: that is how it replaces a lane's
                # credential without a gap, and both are its own party.
                for other in self.state['credentials'].values():
                    if not isinstance(other, dict) or other.get('agent_id') or other.get('project_id') != project_id \
                            or other.get('user_id') == principal.user_id or not self._credential_live(other, moment):
                        continue
                    theirs = other.get('actor')
                    if self._holds(theirs, actor) or self._holds(actor, theirs):
                        raise conflict('The name %s is held by a working credential of this project that another account '
                                       'issued (%s, issued by %s). A name has one issuer at a time: have that credential '
                                       'revoked first, or choose another name'
                                       % (actor, theirs, self._owner_name(other.get('user_id'))),
                                       {'held_by_credential': other.get('id')})
            secret = new_token()
            # ``created_at`` is informational and stays on the raw clock; the credential's
            # expiry is stamped on the monotone clock, so a credential issued during a
            # forward jump that is later corrected does not live late. ``issued_raw`` keeps
            # the real issuance instant, so the TTL still bounds it while the monotone floor
            # is pinned ahead of the corrected host clock.
            credential = {
                'id': 'cred_' + secrets.token_hex(8),
                'user_id': principal.user_id,
                'project_id': project_id,
                'label': label or 'worker',
                'scopes': list(requested),
                'actor': actor,
                # The backend read the project's tracker rows and this name was free when it
                # was issued: every row under it from now on is this credential's own, so no
                # later write needs to read the tracker again (kittrial-5bb.188 item 1). A
                # credential issued before that rule has no mark and is judged against the
                # tracker ONCE, at its first write (item 5).
                'actor_rows_checked': bool(actor_checked),
                'token_hash': token_hash(secret),
                'created_at': now_iso(self._now()),
                'issued_raw': self._raw_now(),
                'last_used': None,
                'expires_at': moment + self.credential_ttl,
                'revoked': False,
            }
            if isinstance(actor_waived, dict):
                # A superuser allowed a name the tracker already holds (kittrial-5bb.188 item
                # 4). Its own mark, NOT actor_rows_checked: who used the waiver, why, and when.
                credential['actor_waived'] = {
                    'by': actor_waived.get('by'),
                    'reason': actor_waived.get('reason'),
                    'at': now_iso(self._now()),
                }
            with self._widening() as change:
                change.created(self.state['credentials'], credential['id'])
                change.created(self.state['credential_tokens'], token_hash(secret))
                self.state['credentials'][credential['id']] = credential
                self.state['credential_tokens'][token_hash(secret)] = credential['id']
                change.save()
            if self._page_worker_credential_ids is not None:
                self._index_worker_credential(self._page_worker_credential_ids, credential['id'], credential)
        answer = {'id': credential['id'], 'project': project_id, 'label': credential['label'],
                  'scopes': list(requested), 'actor': actor, 'secret': secret,
                  'expires_at': now_iso(credential['expires_at']), 'secret_available': True}
        if 'actor_waived' in credential:
            answer['actor_waived'] = dict(credential['actor_waived'])
        return answer

    @staticmethod
    def credential_effective_expiry(credential):
        """The stored deadline AS READ, capped from the most recent legitimate write.

        The cap is the shared :func:`http_authority.credential_expiry_cap`: 366 days from
        ``agent_written_raw`` (issuance or the last extension), falling back to the
        issuance stamp for a record written before the field existed (kittrial-5bb.294
        item 4). Records with no readable stamp, or no numeric deadline, are returned
        untouched, so the older legacy reader keeps its meaning.
        """
        expires = credential.get('expires_at')
        cap = credential_expiry_cap(credential)
        if cap is None or type(expires) is bool or not isinstance(expires, (int, float)):
            return expires
        if not math.isfinite(expires):
            return expires
        return min(float(expires), cap)

    @staticmethod
    def credential_effective_raw_expiry(credential):
        """The raw deadline AS READ, capped like :meth:`credential_effective_expiry`."""
        raw = credential.get('agent_raw_expires_at')
        cap = credential_expiry_cap(credential)
        if cap is None or type(raw) is bool or not isinstance(raw, (int, float)):
            return raw
        if not math.isfinite(raw):
            return raw
        return min(float(raw), cap)

    @staticmethod
    def agent_credential_raw_deadline(credential, credential_ttl):
        if 'agent_raw_expires_at' in credential:
            return Service.credential_effective_raw_expiry(credential)
        issued = credential.get('issued_raw')
        return issued + credential_ttl if issued is not None else None

    @staticmethod
    def agent_credential_time_left(credential, moment, raw_moment, credential_ttl):
        """Remaining time for a working key on the earlier of its two clocks."""
        left = Service.credential_effective_expiry(credential) - moment
        raw = Service.agent_credential_raw_deadline(credential, credential_ttl)
        return left if raw is None else min(left, raw - raw_moment)

    @staticmethod
    def last_working_agent_key(credentials, moment, raw_moment, credential_ttl=CREDENTIAL_TTL_SECONDS):
        """Return the longest-lived working key, preferring ordinary keys when present."""
        working = ((bool(set(key.get('scopes') or ()) - http_authority.CLOSED_AGENT_KEY_SCOPES),
                    Service.agent_credential_time_left(key, moment, raw_moment, credential_ttl), key)
                   for key in credentials if http_authority.credential_live(
                       key, moment, raw_moment, credential_ttl=credential_ttl))
        _, left, key = max(working, key=lambda item: (item[0], item[1], item[2]['id']),
                           default=(False, None, None))
        return key, left

    AGENT_CREDENTIAL_WARNING_FIELDS = ('agent_credential_warning_days', 'agent_credential_urgent_days', 'expiry_warning')

    def warning_health(self, failed):
        with self._warning_lock:
            if self._warnings_failed == failed:
                return
            self._warnings_failed = failed
        try:
            print('Agent sign-in warnings unavailable.' if failed else 'Agent sign-in warnings restored.',
                  file=sys.stderr, flush=True)
        except Exception:
            pass  # Logging must not cost the response either.

    def optional_warning(self, read, *args, **kwargs):
        try:
            result = read(*args, **kwargs)
        except Exception:
            self.warning_health(True)
            return None
        if result is not None:  # A session without an agent key proves nothing about recovery.
            self.warning_health(False)
        return result

    def _credential_end(self, credential):
        try:
            end = credential.get('expires_at')
            if not http_authority._finite_clock(end):
                return None
            if credential.get('agent_id'):
                end = self.credential_effective_expiry(credential)
                if 'agent_raw_expires_at' in credential or credential.get('issued_raw') is not None:
                    stamp = credential.get('agent_raw_expires_at', credential.get('issued_raw'))
                    if not http_authority._finite_clock(stamp):
                        return None
                    end = min(end, self.agent_credential_raw_deadline(credential, self.credential_ttl))
            if 1 <= time.gmtime(end).tm_year <= 9999:
                return now_iso(end)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
        return None

    def _credential_status(self, credential, moment, working, raw_moment):
        if working is None:
            working = self._credential_live(credential, moment, raw_moment=raw_moment)
        view = {'id': credential['id'], 'expires_at': self._credential_end(credential),
                'working': bool(working), 'revoked': bool(credential.get('revoked')), 'expires_soon': False}
        if isinstance(credential.get('suspended'), dict):
            view['suspended'] = {'at': credential['suspended'].get('at'), 'reason': credential['suspended'].get('reason')}
        return view

    def _shown_expiry(self, credential, moment, working=None, raw_moment=None):
        expiry = self.optional_warning(self.agent_credential_expiry_view, credential, moment=moment,
                                       working=working, raw_moment=raw_moment)
        return expiry if expiry is not None else self._credential_status(credential, moment, working, raw_moment)

    def agent_credential_expiry_view(self, credential, moment=None, *, policy=None, working=None, raw_moment=None):
        """Secret-free expiry metadata, also safe for a project's owner controls."""
        moment = self._expiry_now() if moment is None else moment
        policy = self.agent_credential_policy() if policy is None else policy
        view = self._credential_status(credential, moment, working, raw_moment)
        warning = policy['agent_credential_warning_days']
        urgent = policy['agent_credential_urgent_days']
        level = None
        if view['working'] and view['expires_at'] and warning:
            raw_now = self._raw_now() if raw_moment is None else raw_moment
            remaining = self.agent_credential_time_left(credential, moment, raw_now, self.credential_ttl)
            if remaining <= warning * 86400:
                level = 'urgent' if urgent and remaining <= urgent * 86400 else 'warning'
        view.update(agent_credential_warning_days=warning, agent_credential_urgent_days=urgent,
                    expiry_warning=level, expires_soon=level is not None)
        return view

    def agent_credential_warnings(self, agents):
        """Warn owners about an agent only when its last working key is ending."""
        try:
            warnings, failed = self._agent_credential_warnings(agents)
        except Exception:
            self.warning_health(True)
            return []
        self.warning_health(failed)
        return warnings

    def _agent_credential_warnings(self, agents):
        warnings = []
        failed = False
        moment = self._request_expiry_moment()
        raw_now = self._raw_now()
        with self.store.lock:
            policy = self.agent_credential_policy()
            credentials = self.state['credentials']
            for agent in agents:
                try:
                    owner = self.state['users'].get(agent['owner'])
                    if not agent['enabled'] or not owner or owner.get('disabled'):
                        continue
                    keys = (credentials.get(view['id']) for view in agent['credentials'])
                    keys = (key for key in keys if key and key.get('agent_id') == agent['id']
                            and key.get('user_id') == agent['owner'] and key.get('project_id') is None)
                    key, _ = self.last_working_agent_key(keys, moment, raw_now, self.credential_ttl)
                    if key is None:
                        continue
                    expiry = self.agent_credential_expiry_view(key, moment=moment, policy=policy,
                                                               working=True, raw_moment=raw_now)
                    if expiry['expiry_warning']:
                        warnings.append({
                            'agent_id': agent['id'], 'agent_name': agent['name'],
                            'credential_id': key['id'], 'expires_at': expiry['expires_at'],
                            **{field: expiry[field] for field in self.AGENT_CREDENTIAL_WARNING_FIELDS},
                        })
                except Exception:
                    failed = True
        return sorted(warnings, key=lambda item: (item['expiry_warning'] != 'urgent', item['expires_at'],
                                                  item['agent_id'])), failed

    def credential_view(self, credential, moment=None, *, working=None, raw_moment=None):
        stamp = self._pending_activity.get(('credential', credential['id']))
        last_used = credential.get('last_used')
        if stamp is not None and self._activity_record(stamp) is credential:
            last_used = stamp.moment if last_used is None else max(last_used, stamp.moment)
        view = {'id': credential['id'], 'project': credential['project_id'],
                'agent': credential.get('agent_id'),
                'label': credential['label'], 'scopes': list(credential['scopes']),
                'actor': credential.get('actor'), 'revoked': credential['revoked'],
                'created_at': credential['created_at'], 'last_used': last_used,
                'expires_at': None}
        if credential.get('agent_id'):
            view.update(self._shown_expiry(credential, moment, working, raw_moment))
        else:
            view['expires_at'] = self._credential_end(credential)
        # A revoke that stated the key was compromised names when (kittrial-5bb.669): the one
        # fact the scores fold lists voids by.
        if credential.get('compromised_at'):
            view['compromised_at'] = credential['compromised_at']
        # A waived name is shown as allowed, by whom and when (kittrial-5bb.188 item 4): it is
        # not colliding and it does write. Never actor_rows_checked: the two are distinct.
        if isinstance(credential.get('actor_waived'), dict):
            view['actor_waived'] = dict(credential['actor_waived'])
        return view

    def revoke_credential(self, principal, project_id, credential_id, request_id=None):
        if principal is None or principal.via == 'credential':
            raise forbidden('A worker credential cannot revoke credentials')
        with self.store.lock:
            self._refresh_authority(principal)
            self.require_project(principal, project_id, 'viewer')
            credential = self.state['credentials'].get(credential_id)
            if not isinstance(credential, dict) or credential.get('project_id') != project_id:
                raise not_found('Credential not found')
            own = credential['user_id'] == principal.user_id
            if not (principal.superuser or own):
                _, role = self.require_project(principal, project_id, 'owner')
            if credential['revoked']:
                return {'id': credential_id, 'revoked': True}
            credential['revoked'] = True
            # The revocation instant bounds a later renewal's claim to this credential's rows
            # (kittrial-5bb.188 item 3). A record revoked before this field existed carries no
            # time and lends nothing, which is the fail-closed reading.
            credential['revoked_at'] = now_iso(self._now())
            self._save_narrowing()
        return {'id': credential_id, 'revoked': True}

    # -- web interface reads (kittrial-5bb.20) ----------------------------------
    #
    # Each read re-checks live authority itself (the route checks it too), so a
    # caller that reaches these methods some other way still meets the boundary.
    def list_members(self, principal, project_id):
        """The project's members with their display identity and role.

        Readable by anyone who may read the project (``CAP_READ``): the same
        principals already see the member ids in :meth:`project_view`. Only public
        account fields are returned; never a verifier, session or credential.
        """
        with self.store.lock:
            self.check_authority(principal, project_id, CAP_READ)
            # Account state (disabled, superuser) is administrative detail: only a
            # principal that administers this project's membership receives it.
            try:
                self.check_authority(principal, project_id, CAP_PROJECT_ADMIN)
                admin = True
            except HttpError:
                admin = False
            members = self.state['memberships'].get(project_id, {})
            items = []
            for user_id, role in members.items():
                user = self.state['users'].get(user_id) or {}
                item = {'user_id': user_id, 'username': user.get('username'),
                        'display_name': user.get('display_name') or user_id, 'role': role}
                if admin:
                    item['disabled'] = bool(user.get('disabled'))
                    item['superuser'] = bool(user.get('superuser'))
                items.append(item)
        items.sort(key=lambda m: ((m['display_name'] or '').lower(), m['user_id']))
        return items

    def list_worker_credentials(self, principal, project_id):
        """Metadata of the project's worker credentials: never a secret or its hash.

        Project administration (owner/superuser) only, the same authority that may
        issue them. Personal-agent credentials are governed on the agent routes and
        are not listed here.
        """
        with self.store.lock:
            self.check_authority(principal, project_id, CAP_PROJECT_ADMIN)
            items = []
            for credential in self.state['credentials'].values():
                if not isinstance(credential, dict) or credential.get('agent_id') or \
                        credential.get('project_id') != project_id:
                    continue
                view = self.credential_view(credential)
                view['user_id'] = credential.get('user_id')
                view['user_name'] = self._owner_name(credential.get('user_id'))
                if isinstance(view.get('actor_waived'), dict):
                    # The owner list names the person who allowed the name, not only their id
                    # (kittrial-5bb.188 item 4).
                    view['actor_waived']['by_name'] = self._owner_name(view['actor_waived'].get('by'))
                items.append(view)
        items.sort(key=lambda c: (c['created_at'] or '', c['id']))
        return items

    def lookup_account(self, principal, project_id, username, request_id=None):
        """Exact username lookup for adding a member to ``project_id``.

        Only a principal that may administer that project's membership can ask. The
        match is exact (case-insensitive, as usernames are unique that way); a
        missing, disabled or malformed-but-valid name all give the same 404.

        Residual risk: any session may create a project and so administer one, so a
        determined account holder can still test usernames one at a time. Each
        principal is therefore held to :data:`LOOKUP_MAX_PER_WINDOW` lookups per
        :data:`LOOKUP_WINDOW_SECONDS` (429 beyond it), and every authorized lookup is
        audited on the project with a keyed digest of the queried name (see
        :meth:`_lookup_digest`), never the name.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to look up accounts')
        if not isinstance(username, str) or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_.@-]{1,63}', username):
            raise invalid('username must be 2-64 characters of letters, digits, . _ @ -')
        with self.store.lock:
            self.check_authority(principal, project_id, CAP_PROJECT_ADMIN)
            digest = 'username_hmac=' + self._lookup_digest(username)
            cutoff = self._now() - self.lookup_window
            recent = [t for t in self._lookups.get(principal.user_id, []) if t >= cutoff]
            if len(recent) >= self.lookup_max:
                self._lookups[principal.user_id] = recent
                self.audit(request_id, principal, 'accounts.lookup', 'throttled',
                           project_id=project_id, reason=digest)
                self.store.save()
                raise throttled('Too many account lookups; wait a few minutes and try again')
            recent.append(self._now())
            self._lookups[principal.user_id] = recent
            user_id = self.state['usernames'].get(username.lower())
            user = self.state['users'].get(user_id) if user_id else None
            found = bool(user) and not user.get('disabled')
            self.audit(request_id, principal, 'accounts.lookup',
                       'found' if found else 'not_found', project_id=project_id, reason=digest)
            self.store.save()
            if not found:
                raise not_found('No active account with that username')
            return {'id': user['id'], 'username': user['username'],
                    'display_name': user['display_name']}

    def _lookup_digest(self, username):
        """HMAC-SHA256 (first 16 hex) of the lower-cased username under a deployment key.

        The key is 32 random bytes generated once and kept only in the private service
        state (``lookup_audit_key``); it is never logged, audited or returned. A reader
        of the audit can see that the same name was probed repeatedly but cannot
        reverse a digest by hashing a dictionary of likely usernames. Call with
        ``store.lock`` held.
        """
        key = self.state.get('lookup_audit_key')
        if not isinstance(key, str) or len(key) < 32:
            key = self.state['lookup_audit_key'] = secrets.token_hex(32)
            self.store.save()
        return hmac.new(bytes.fromhex(key), username.lower().encode('utf-8'),
                        hashlib.sha256).hexdigest()[:16]

    def actor_names(self, actors):
        """Display names for task actors (account ids and agent ids), best effort.

        Anything that is neither a known account nor a known agent keeps its label.
        Canonical rows may carry a structured (non-string) author; looking one of
        those up simply finds no name.
        """
        names = ActorNames()
        with self.store.lock:
            for actor in actors:
                if not isinstance(actor, str) or actor in names:
                    continue
                user = self.state['users'].get(actor)
                agent = self.state['agents'].get(actor)
                if isinstance(user, dict):
                    names[actor] = user.get('display_name') or actor
                elif isinstance(agent, dict):
                    names[actor] = '%s (agent of %s)' % (agent.get('name') or actor,
                                                         self._owner_name(agent.get('owner')))
                else:
                    names[actor] = actor
        return names

    def actor_person(self, actor):
        """The account behind a task actor: an agent's owner, or the account itself.

        Anything that is neither a known agent nor a known account is its own label, so
        two unknown labels are the same person only when they are equal.
        """
        with self.store.lock:
            return http_actor_person(self.state, actor)

    def actor_parties(self, actor, project_id=None, full=False, *, worker_credential_ids=None):
        """The accounts a task actor's work belongs to: its PARTY, as a set.

        With the setting off this is ``{actor_person(actor)}`` and nothing else, so every rule
        that asks it answers as before. With it on, one party is an account, every agent that
        account made, and every worker credential that account issued (kittrial-5bb.199):

        * an agent: its owner; an account: itself;
        * a name whose FIRST SEGMENT is an account or an agent (``ACCOUNT/x``, ``AGENT/x``):
          that account, before any credential is looked at. Only that account's own
          credentials can write such a name: one issued with no name writes under its
          issuer's account id and any label below it, and an agent's under the agent's;
        * any other name written under a WORKER CREDENTIAL of ``project_id``: every account
          that has ever issued a credential whose actor namespace holds the name (the name
          itself, or ``name/...``), working, revoked or expired. Nothing on a record says
          which credential wrote it, and a moment cannot say it either (the tracker's stamp
          is up to a second later than this service's clock), so where more than one account
          has held a name, the work is of each of them: that only ever refuses more;
        * anything else: the name itself. A writer that is no account, no agent and under no
          credential record (a name of the host route) is its own party.
        """
        # ``full``: an agent that approves is judged by party whatever the setting says
        # (kittrial-5bb.209); a person's approval follows the setting.
        with self.store.lock:
            if not (self.approval_by_another_party or full):
                return {http_actor_person(self.state, actor)}
            return full_actor_parties(self.state, actor, project_id, worker_credential_ids=worker_credential_ids)

    @staticmethod
    def _holds(namespace, name):
        """Whether a credential issued with ``namespace`` may write under ``name``."""
        # A credential issued with NO name has ``actor`` None and holds no name: it writes under its
        # issuer's account id, which no other account can be issued (review of kittrial-5bb.199, round 2:
        # a None here raised AttributeError and answered 500 to every other account's named credential).
        #
        # The head is compared CASE-FOLDED, as the tracker's own name rule folds it (kittrial-5bb.199
        # round 2, N2: actor_names.head). ``IT-A745`` and ``it-a745`` are one name: a second account may
        # not take the other spelling, and work under either spelling belongs to everyone who held it.
        # Without this, the first holder's credentials could be revoked and the other account issued the
        # lower-case name with no waiver, after which old work belonged to both and neither could approve.
        return namespace_holds(namespace, name)

    def note_settings(self):
        """Record what the installation's settings are at this start; answers ``(was, is)``.

        Turning ``approval_by_another_party`` on or off is done outside the service (a flag,
        or the office configuration) and used to leave no trace. The state keeps what the
        last start had, and a start whose rule differs from a readable record writes one
        audit entry. A record that is anything but a JSON ``true`` or ``false`` -- absent,
        null, a string such as ``"yes"`` or ``"false"``, a list, an object or a number -- is
        UNKNOWN, not off (kittrial-5bb.199 round 2, N5): the entry and the start line say so
        rather than inventing an ``off -> on`` change or staying silent after a lost ON.
        """
        with self.store.lock:
            seen = self.state.get('settings_seen')
            raw = seen.get('approval_by_another_party') if isinstance(seen, dict) else None
            was = raw if isinstance(raw, bool) else None
            now = bool(self.approval_by_another_party)
            if was != now:
                self.audit(None, None, 'settings.approval_by_another_party', 'committed',
                           reason='%s -> %s at service start'
                                  % ('unknown' if was is None else ('on' if was else 'off'),
                                     'on' if now else 'off'))
                self.state['settings_seen'] = {'approval_by_another_party': now}
                self.store.save()
            return was, now

    def username_of(self, user_id):
        """The account's username, read under the store lock (``None`` if unknown)."""
        with self.store.lock:
            user = self.state['users'].get(user_id)
            return user.get('username') if isinstance(user, dict) else None

    # -- personal agents -------------------------------------------------------
    #
    # An agent is a personal identity owned by exactly one user: "Kestrel, agent of
    # Priya". It is NOT a project role and NOT a user account. It may be granted access
    # to projects its owner belongs to, and every grant is capped at the owner's LIVE
    # role on that project by the same ``http_authority.decide`` rule the .19 worker
    # credentials use, so a demotion, removal or account disable narrows or stops the
    # agent on its next request. ``working_directory`` is a free-text hint for the
    # owner's own machine; the server stores it and never reads it, and only the owner
    # (or a superuser) ever receives it in a response.
    def agent_approves(self, agent_id, project_id, moment=None, *, credential_ids=None, raw_now=_RAW_READING_UNSET):
        """Whether a live credential of the agent may approve in the project now: it holds the
        coordinator grant there and its account is a coordinator or an owner (kittrial-5bb.209).

        :func:`http_authority.agent_grant_effective` under the store lock, against the expiry and
        raw clocks. The review queue uses it to decide what an agent is offered; the same function
        is the grant step of the by-agent decision, which the approve route and integration ask
        (kittrial-5bb.560), so it is a gate there."""
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            raw_now = self._raw_now() if raw_now is _RAW_READING_UNSET else raw_now
            return http_authority.agent_grant_effective(
                self.state, agent_id, project_id, moment, raw_now,
                credential_ids=credential_ids, legacy_ttl=self.credential_ttl,
            )

    def agent_review_standing(self, agent_id, project_id, moment=None, *, credential_ids=None,
                              raw_now=_RAW_READING_UNSET):
        """``(may_review, owner_approves)`` for one agent in one project, from live state.

        ``may_review``: a live credential of the agent holds the reviews capability there
        (its scope, capped by its owner's current role). ``owner_approves``: the agent's
        owner can approve in that project. Used to decide which review work an agent is
        shown (kittrial-5bb.115); it grants nothing. The caller may share both expiry
        readings with the approval projection. An explicit unavailable reading stays unavailable.

        The page can supply candidate IDs from its roster scan. Their records are
        resolved under the same lock as the live agent and owner.
        """
        with self.store.lock:
            agent = self.state['agents'].get(agent_id)
            if not isinstance(agent, dict) or not agent.get('enabled') or \
                    project_id not in (agent.get('projects') or []):
                return False, False
            owner = self.state['users'].get(agent.get('owner'))
            if not isinstance(owner, dict) or owner.get('disabled'):
                return False, False
            role = self.state.get('memberships', {}).get(project_id, {}).get(owner['id'])
            approves = bool(owner.get('superuser')) or CAP_APPROVE in ROLE_CAPABILITIES.get(role, frozenset())
            moment = self._expiry_now() if moment is None else moment
            raw_now = self._raw_now() if raw_now is _RAW_READING_UNSET else raw_now
            credentials = (self.state.get('credentials', {}).values() if credential_ids is None
                           else self._roster_credentials(agent, credential_ids))
            for credential in credentials:
                if not isinstance(credential, dict) or credential.get('agent_id') != agent_id or \
                        credential.get('user_id') != owner['id']:
                    continue
                try:
                    if CAP_REVIEWS in http_authority.credential_capabilities(
                            self.state, credential, owner, project_id, now=moment, raw_now=raw_now,
                            legacy_ttl=self.credential_ttl):
                        return True, approves
                except AuthorityDenied:
                    continue
            return False, approves

    def agent_actor(self, agent):
        """The stable attribution label an agent's API writes carry."""
        return agent['id']

    @staticmethod
    def _agent_name(name):
        if not isinstance(name, str) or not AGENT_NAME.fullmatch(name.strip()):
            raise invalid('Agent name must be 1-64 characters of letters, digits, '
                          'space, . _ -')
        # The name also names the owner's secret file (agent_secret_file); a name with
        # no letter or digit would fall back to the generic "agent" file.
        if not re.search(r'[A-Za-z0-9]', name):
            raise invalid('Agent name must contain a letter or digit')
        return name.strip()

    def _check_agent_file_name(self, owner_id, name, exclude_id=None):
        """Refuse a name whose secret file would clash with another of the owner's agents.

        The secret file is named from the agent name (``agent_slug``: lowercase letters,
        digits and hyphens, at most 40 characters), so "Build bot", "build-bot" and
        "Build_Bot" share one file, as do names that agree in their first 40
        characters. Two agents of the same owner live in the same user profile, so a
        second one would overwrite the first one's secret: refuse it with 409. Other
        owners may reuse the name (different profile). Existing clashes in old state are
        left alone and stay readable. Call with ``store.lock`` held.
        """
        slug = agent_slug(name)
        for other in self.state['agents'].values():
            if other.get('owner') == owner_id and other.get('id') != exclude_id and \
                    agent_slug(other.get('name')) == slug:
                raise conflict(
                    'Agent name "%s" would share the secret file %s with your agent "%s" (%s). '
                    'Choose a name that differs in more than case or punctuation.'
                    % (name, agent_secret_file(name)['name'], other.get('name'), other.get('id')),
                    {'clashes_with': other.get('id'),
                     'secret_file': agent_secret_file(name)['name']})

    @staticmethod
    def _has_forbidden_text_char(value):
        for c in value:
            code = ord(c)
            if code < 32 or 0x7f <= code <= 0x9f or not c.isprintable():
                return True
            if unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp'):
                return True
        return False

    @classmethod
    def _agent_text(cls, value, field, limit):
        if value is None:
            return None
        if not isinstance(value, str):
            raise invalid('%s must be text' % field)
        if cls._has_forbidden_text_char(value):
            raise invalid('%s must be at most %d printable characters' % (field, limit))
        text = value.strip()
        if not text:
            return None
        if len(text) > limit:
            raise invalid('%s must be at most %d printable characters' % (field, limit))
        return text

    #: Bounded Windows/POSIX path root: POSIX `/`, home `~` (`~` or `~/...`), Windows drive
    #: `[A-Za-z]:\` / `[A-Za-z]:/`, or UNC `\\host\share`.
    _WORKING_DIR_ROOT = re.compile(
        r'^(?:[A-Za-z]:[\\/]+|\\\\[A-Za-z0-9._-]+[\\/]+[A-Za-z0-9._$-]+(?:[\\/]+|$)|~(?:[\\/]+|$)|/+)'
    )
    #: Bounded folder segment: letters, digits, `.`, `_`, `-`, and single internal spaces,
    #: never ending in `.`, never containing `..` or `. ` (sentence punctuation), and at most
    #: 3 spaces per segment so prose sentences cannot masquerade as a folder path.
    _WORKING_DIR_SEGMENT = re.compile(r'^[A-Za-z0-9._-]+(?: [A-Za-z0-9._-]+){0,3}$')

    @classmethod
    def _agent_working_directory(cls, value, *, allow_empty=True):
        if value is None:
            if allow_empty:
                return None
            raise invalid('working_directory must be a valid Windows or POSIX folder path (1-%d characters)'
                          % AGENT_DIRECTORY_MAX)
        if not isinstance(value, str):
            raise invalid('working_directory must be text')
        if cls._has_forbidden_text_char(value):
            raise invalid('working_directory must not contain control, non-printable, or bidi characters')
        text = value.strip()
        if not text:
            if allow_empty:
                return None
            raise invalid('working_directory must be a valid Windows or POSIX folder path (1-%d characters)'
                          % AGENT_DIRECTORY_MAX)
        if len(text) > AGENT_DIRECTORY_MAX:
            raise invalid('working_directory must be at most %d printable characters' % AGENT_DIRECTORY_MAX)
        match = cls._WORKING_DIR_ROOT.match(text)
        if not match:
            raise invalid('working_directory must be an absolute or home-relative Windows or POSIX path')
        rest = text[match.end():].rstrip('/\\')
        if rest:
            segments = re.split(r'[\\/]+', rest)
            for seg in segments:
                if (not seg or len(seg) > 128 or seg in ('.', '..')
                        or '..' in seg or '. ' in seg or seg.endswith('.')
                        or not cls._WORKING_DIR_SEGMENT.fullmatch(seg)):
                    raise invalid('working_directory must be a valid Windows or POSIX folder path, not prose')
        return text

    def _visible_project_ids(self, principal):
        """Project ids ``principal`` may read, without raising.

        The same visibility :meth:`list_projects` answers with: a superuser sees every
        project, a session the projects its membership names, and a credential only the
        projects its grant names while its issuer is still a member. Used where one
        account is told something about ANOTHER account's memberships
        (kittrial-5bb.355): the answer is intersected with this set, so it never names a
        project the caller could not already see.
        """
        if principal is None:
            return set()
        projects = self.state['projects']
        if principal.via == 'credential':
            if principal.agent_id:
                agent = self.state['agents'].get(principal.agent_id) or {}
                named = [pid for pid in (agent.get('projects') or []) if pid in projects]
            else:
                pid = principal.credential_project
                named = [pid] if pid in projects else []
            return {pid for pid in named
                    if principal.superuser or
                    principal.user_id in self.state['memberships'].get(pid, {})}
        if principal.superuser:
            return set(projects)
        return {pid for pid in projects
                if principal.user_id in self.state['memberships'].get(pid, {})}

    def _owner_grantable_projects(self, owner_id, principal, *, visible_projects=None):
        """Projects the agent's owner may be granted, as THIS reader may learn them.

        :meth:`_agent_projects` admits a project the owner is a live member of, or any
        existing project when the owner is a superuser (the pre-existing owner rule).
        The answer is limited to the projects ``principal`` may read, so a view of
        another account's agent never reveals that its owner belongs to a project this
        reader cannot see (kittrial-5bb.355, the coordinator's addition).
        """
        visible = self._visible_project_ids(principal) if visible_projects is None else visible_projects
        owner = self.state['users'].get(owner_id) or {}
        if owner.get('superuser'):
            return sorted(visible)
        return sorted(pid for pid in visible
                      if owner_id in self.state['memberships'].get(pid, {}))

    def _agent_projects(self, principal, projects, owner_id=None):
        """Validate a requested agent grant against the *owner's* live membership.

        A grant may only name projects the agent's owner can already read. For the
        owner's own request that is the pre-existing rule; for a superuser changing
        somebody else's agent it means a superuser may **not** store a project outside
        the owner's membership, because such a grant can only ever be a leak waiting to
        be read. The stored list is a *ceiling*: the live role cap in
        :func:`http_authority.decide` is still applied on every request, and attention
        re-authorizes each project at read time.

        The refusal is a plain ``404 Project not found`` for a caller who cannot see the
        project (no leak). When the caller CAN see it (a superuser, or a member of that
        project) the same not-found path says plainly that the agent's owner is not a
        member (kittrial-5bb.355): the rule is unchanged, only the sentence is clearer.
        """
        if projects is None:
            return []
        if not isinstance(projects, list) or len(projects) > AGENT_PROJECTS_MAX:
            raise invalid('projects must be a list of at most %d project ids'
                          % AGENT_PROJECTS_MAX)
        granted = []
        for pid in projects:
            if not isinstance(pid, str) or not AGENT_PROJECT_ID.fullmatch(pid):
                raise invalid('Invalid project id in agent grant')
            if pid not in granted:
                granted.append(pid)
        owner_id = owner_id or principal.user_id
        owner = self.state['users'].get(owner_id) or {}
        owner_is_superuser = bool(owner.get('superuser'))
        for pid in granted:
            if pid not in self.state['projects']:
                raise not_found('Project not found')
            if not owner_is_superuser and \
                    owner_id not in self.state['memberships'].get(pid, {}):
                # Only a caller who can already see the project is told whose
                # membership is missing; everyone else keeps the plain sentence, so
                # the answer never reveals a project it did not reveal before.
                if pid in self._visible_project_ids(principal):
                    raise not_found(self._owner_not_member_message(owner_id, pid))
                raise not_found('Project not found')
        return granted

    def _owner_not_member_message(self, owner_id, project_id):
        """The clearer refusal for a caller who can see the project (kittrial-5bb.355).

        Same 404 path as ``Project not found``; the sentence names the agent's owner
        and the project, and the move that fixes it, because this caller already sees
        both. It is never used for a caller who cannot see the project.
        """
        project = self.state['projects'].get(project_id) or {}
        return "%s is not a member of %s: add them under the project's Members first" % (
            self._owner_name(owner_id), project.get('name') or project_id)

    def check_agent_grant(self, principal, projects, owner_id=None):
        """Judge an agent grant without writing anything (kittrial-5bb.183 review item 1).

        ``create_agent`` calls :meth:`_agent_projects` on the way in; the route calls this
        first so that a caller with no right over a named project keeps the service's own
        404 (a project the owner cannot see, or one that does not exist) instead of being
        answered the route's unknown-field refusal and its field list.
        """
        with self.store.lock:
            self._refresh_authority(principal)
            return self._agent_projects(principal, projects, owner_id=owner_id)

    def _agent(self, agent_id):
        agent = self.state['agents'].get(agent_id)
        if not isinstance(agent, dict):
            raise not_found('Agent not found')
        return agent

    def _agent_owned(self, principal, agent_id):
        """Return the agent when ``principal`` may administer it, else 404.

        A non-owner must not learn whether the id exists, so an unauthorized read is
        reported exactly like a missing agent.
        """
        agent = self._agent(agent_id)
        if not (principal.superuser or agent['owner'] == principal.user_id):
            raise not_found('Agent not found')
        return agent

    def _owner_name(self, user_id):
        user = self.state['users'].get(user_id) or {}
        return user.get('display_name') or user_id

    def _agent_credentials(self, agent):
        return [c for c in self.state['credentials'].values()
                if c.get('agent_id') == agent['id']]

    @staticmethod
    def _index_worker_credential(index, credential_id, credential):
        actor, project = credential.get('actor'), credential.get('project_id')
        if isinstance(actor, str) and actor and isinstance(project, str):
            bucket = http_authority.worker_namespace_key(project, actor)
            index.setdefault(bucket, []).append(credential_id)

    def _roster_credential_ids(self, agents, *, worker_ids=None):
        """Group identities once for the visible roster while its lock is held."""
        grouped = {agent['id']: [] for agent in agents}
        if grouped:
            for credential_id, credential in self.state['credentials'].items():
                if not isinstance(credential, dict):
                    continue
                agent_id = credential.get('agent_id')
                ids = grouped.get(agent_id)
                if ids is not None:
                    ids.append(credential_id)
                elif worker_ids is not None and not agent_id:
                    self._index_worker_credential(worker_ids, credential_id, credential)
        return {agent_id: tuple(ids) for agent_id, ids in grouped.items()}

    def _roster_credentials(self, agent, credential_ids):
        """Resolve the grouped identities against the live map under the roster lock."""
        live = self.state['credentials']
        return tuple(credential for cid in credential_ids
                     if isinstance(credential := live.get(cid), dict) and credential.get('agent_id') == agent['id'])

    def _credential_live(self, credential, moment=None, *, raw_moment=None):
        """Whether a credential still works: not revoked, not suspended (kittrial-5bb.607 r2), and not expired on
        either clock. A suspended one is therefore not extended, not counted toward AGENT_MAX_CREDENTIALS and not
        read for an agent's inferred scopes, until an operator confirms it."""
        moment = self._expiry_now() if moment is None else moment
        if credential.get('revoked') or credential.get('suspended'):
            return False
        if raw_moment is None:
            return not self._credential_expired(credential, moment)
        return not self._credential_expired(credential, moment, raw_moment=raw_moment)

    def _scope_names(self, scopes):
        """A caller's list of scopes as a tuple in the order given, or None when none was sent.

        Anything that is not a list of known scope names is refused: a number or ``true`` used
        to answer 500, an object was read as its keys. A name given twice counts once.
        """
        if scopes is None or (isinstance(scopes, (list, tuple)) and not scopes):
            return None
        if not isinstance(scopes, (list, tuple)):
            raise invalid('scopes must be a list of scope names')
        names = []
        for scope in scopes:
            if not isinstance(scope, str) or scope not in CREDENTIAL_SCOPES:
                raise invalid('Unknown credential scope %r' % (scope,))
            if scope not in names:
                names.append(scope)
        if NUDGES_SCOPE in names and names != [NUDGES_SCOPE]:
            raise invalid('The nudges scope is the nudge carrier\'s alone and is never combined with another scope')
        if VERIFY_SCOPE in names and names != [VERIFY_SCOPE]:
            raise invalid('The verify scope is a standalone verifier credential scope and is never combined with another scope')
        fenced = [name for name in names if name in FENCED_SCOPES]
        if fenced and len(names) > 1:
            raise invalid('The %s scope is fenced: it is never combined with another scope (kittrial-5bb.607)'
                          % fenced[0])
        return tuple(names)

    def agent_scopes(self, agent, moment=None, *, credentials=None):
        """What an agent may do, and where that is known from: ``(scopes, source)``.

        ``set``: the list on the agent record, written when the agent is made and by a renewal
        that sends a list. Once it is there no credential decides anything, working or dead
        (kittrial-5bb.208 review: a revoked credential that was wider used to seed the next
        renewal, so two requests got round the refusal to widen).

        An agent made before the record kept them has none. ``inferred``: its working
        credentials all carry the same list. This is an inference, not proof of its intended
        scopes: revocation or expiry may have left only an unintended credential working.
        Only its own account confirms it through plain renewal; a read writes nothing.
        ``unknown`` (scopes None): none of its credentials
        works, or they do not carry the same, which is what an agent looks like that was
        renewed from the page before this was fixed. Nothing is guessed then: never the
        default four, never a credential that no longer works.
        """
        if 'scopes' in agent:
            stored = agent['scopes']
            # Corruption is not a legacy record. Never infer authority from credentials
            # when a stored value is malformed, including duplicate names.
            if not isinstance(stored, list) or any(not isinstance(scope, str) or scope not in CREDENTIAL_SCOPES
                                                  for scope in stored) or len(stored) != len(set(stored)):
                return None, 'unknown'
            return tuple(stored), 'inferred' if agent.get('scopes_source') == 'inferred' else 'set'
        moment = self._expiry_now() if moment is None else moment
        liveness = self._active_liveness(agent.get('id'), moment) if credentials is None else None
        if liveness is not None:
            live_creds = [credential for credential, is_live in liveness if is_live]
        else:
            raw_now = self._raw_now()
            rows = self._agent_credentials(agent) if credentials is None else credentials
            live_creds = [credential for credential in rows
                          if self._credential_live(credential, moment, raw_moment=raw_now)]
        lists = {tuple(scope for scope in CREDENTIAL_SCOPES if scope in (credential.get('scopes') or ()))
                 for credential in live_creds}
        if len(lists) == 1:
            return next(iter(lists)), 'inferred'
        return None, 'unknown'

    def _record_agent_credential_end(self, agent, credential, now_dt=None):
        """Persist a dead credential's earliest effective end on ``agent`` so pruning cannot lose it (r8 item 3, r9 R8-2)."""
        import wake_status
        capped = dict(credential, expires_at=self.credential_effective_expiry(credential)) if isinstance(credential, dict) else credential
        end_dt, unknown = wake_status._credential_effective_end(capped, now_dt=now_dt)
        if unknown:
            agent['last_credential_end_unknown'] = True
            return
        if end_dt is None:
            return
        prev = wake_status._parse_iso(agent.get('last_credential_ended_at'))
        if prev is None or end_dt > prev:
            agent['last_credential_ended_at'] = wake_status._iso_utc(end_dt)

    def _revoke_agent_credentials(self, agent):
        revoked_iso = now_iso(self._now())
        for credential in self._agent_credentials(agent):
            if not credential.get('revoked'):
                credential['revoked'] = True
                credential['revoked_at'] = revoked_iso
                self._record_agent_credential_end(agent, credential)
        self._prune_agent_credentials(agent)

    @staticmethod
    def _credential_age(credential):
        return (credential.get('agent_issued_raw', credential.get('issued_raw')) or 0,
                credential.get('created_at') or '', credential.get('id') or '')

    @staticmethod
    def _suspended_kept(credential):
        """A suspended credential that is not revoked: it waits for an operator (kittrial-5bb.607 r2)."""
        return isinstance(credential.get('suspended'), dict) and not credential.get('revoked')

    def _prune_agent_credentials(self, agent, moment=None):
        """Delete all but the newest few credentials of the agent that no longer work.

        Caller holds ``store.lock`` and saves. Without it the state grew by a record for every
        renewal for good, and every read of the agent carried them all (kittrial-5bb.208
        review). What goes is the record (label, scopes, when made and last used); that it was
        issued and revoked, by whom and when, remains until the shared audit tail's
        fixed AUDIT_LIMIT retention evicts it. A credential revoked AS COMPROMISED is never
        pruned (kittrial-5bb.669): the scores fold lists the voids made with it by the time
        its record states, for as long as those voids can be read.
        """
        moment = self._expiry_now() if moment is None else moment
        import wake_status
        now_dt = wake_status._now_dt(self._now())
        # A suspended credential is kept, however old, until an operator confirms or revokes it (r2, item 3c).
        dead = sorted((c for c in self._agent_credentials(agent)
                       if not self._credential_live(c, moment) and not self._suspended_kept(c)
                       and not c.get('compromised_at')),
                      key=self._credential_age)
        for credential in dead[:max(0, len(dead) - AGENT_DEAD_CREDENTIALS_KEPT)]:
            self._record_agent_credential_end(agent, credential, now_dt=now_dt)
            self.state['credentials'].pop(credential['id'], None)
            self.state['credential_tokens'].pop(credential.get('token_hash'), None)

    def _wake_credential_snapshot(self, agent, liveness, moment):
        """Build ONE consistent wake-status credential snapshot reusing per-key liveness decisions (r11 r10-wake-liveness)."""
        creds = []
        for raw, is_live in liveness:
            if not isinstance(raw, dict):
                continue
            item = {
                'id': raw.get('id'),
                'working': bool(is_live),
                'revoked': bool(raw.get('revoked')),
                'expires_at': self.credential_effective_expiry(raw),
            }
            if raw.get('revoked_at') is not None:
                item['revoked_at'] = raw.get('revoked_at')
            creds.append(item)
        return {
            'disabled_at': agent.get('disabled_at'),
            'last_credential_ended_at': agent.get('last_credential_ended_at'),
            'last_credential_end_unknown': bool(agent.get('last_credential_end_unknown')),
            'credentials': creds,
        }

    @contextmanager
    def _liveness_scope(self, agent_id, moment, liveness):
        """Expose one per-key liveness snapshot to public scope helpers without altering their signature (r13)."""
        if liveness is None or moment is None or isinstance(moment, bool):
            yield
            return
        local = getattr(self, '_liveness_local', None)
        if local is None:
            local = threading.local()
            self._liveness_local = local
        stack = getattr(local, 'stack', None)
        if stack is None:
            stack = []
            local.stack = stack
        stack.append((agent_id, moment, liveness))
        try:
            yield
        finally:
            stack.pop()

    def _active_liveness(self, agent_id, moment):
        if moment is None or isinstance(moment, bool):
            return None
        local = getattr(self, '_liveness_local', None)
        stack = getattr(local, 'stack', None) if local is not None else None
        if not stack:
            return None
        for entry_id, entry_moment, entry_liveness in reversed(stack):
            if entry_id == agent_id and not isinstance(entry_moment, bool) and entry_moment == moment:
                return entry_liveness
        return None

    def _agent_credential_liveness(self, agent, moment, raw_now, rows=None):
        """Evaluate liveness ONCE per key at the page's clock snapshot (kittrial-5bb.637 r12)."""
        if rows is None:
            ordered = sorted(self._agent_credentials(agent), key=self._credential_age)
        else:
            ordered = sorted(rows, key=self._credential_age)
        return [(c, bool(self._credential_live(c, moment, raw_moment=raw_now))) for c in ordered]

    def _agent_credentials_shown(self, agent, moment=None, *, credentials=None, wake_snapshots=None, raw_moment=None, liveness=None):
        """What an agent read carries: bounded whether or not anything was pruned yet (a
        credential also stops working by expiry, with no write). A credential revoked AS
        COMPROMISED is always carried, whatever its age (kittrial-5bb.669).

        Evaluates liveness ONCE per key at the page's clock snapshot and reuses that single
        decision for live/dead selection, card display, wake evaluation, and scope fields (r12).
        """
        moment = self._expiry_now() if moment is None else moment
        raw_now = self._raw_now() if raw_moment is None else raw_moment
        if liveness is None:
            liveness = self._agent_credential_liveness(agent, moment, raw_now, rows=credentials)
        if wake_snapshots is not None:
            wake_snapshots[agent['id']] = self._wake_credential_snapshot(agent, liveness, moment)
        live = [(c, is_live) for c, is_live in liveness if is_live]
        # kittrial-5bb.607 r2 (condition 4): a suspended credential is always shown, never cut by the dead tail.
        held = [(c, is_live) for c, is_live in liveness if not is_live and self._suspended_kept(c)]
        dead = [(c, is_live) for c, is_live in liveness if not is_live and not self._suspended_kept(c)]
        recent = [pair for pair in dead if not pair[0].get('compromised_at')][-AGENT_DEAD_CREDENTIALS_KEPT:]
        compromised = [pair for pair in dead if pair[0].get('compromised_at')]
        shown = sorted(live + held + recent + compromised, key=lambda pair: self._credential_age(pair[0]))
        views = []
        for credential, is_live in shown:
            view = dict(self.credential_view(credential, moment=moment, working=is_live, raw_moment=raw_now),
                        working=is_live)
            if credential.get('user_id') != agent['owner'] or credential.get('project_id') is not None:
                for field in self.AGENT_CREDENTIAL_WARNING_FIELDS:
                    view.pop(field, None)
            views.append(view)
        return views

    # -- an agent's history (kittrial-5bb.365) ---------------------------------------
    #: The audit actions that make an agent's history, and the word each is shown as.
    AGENT_HISTORY_KINDS = {
        'agents.created': 'created',
        'agents.credentials.issued': 'credential issued',
        'agents.credentials.revoked': 'credential revoked',
        'agents.credentials.compromised': 'credential stated compromised',
        'agents.credentials.extended': 'credential extended',
        'agents.disable': 'disabled',
        'agents.enable': 'enabled',
        'agents.update': 'changed',
        'accounts.disable': 'owner account disabled',
        'agents.project.granted': 'given the project',
        'agents.project.revoke': 'removed from the project',
        'agents.coordinator.grant': 'coordinator grant given',
        'agents.coordinator.revoke': 'coordinator grant ended',
        'agents.release.grant': 'release grant given',
        'agents.release.revoke': 'release grant ended',
    }
    #: Project-bound kinds: a project's view lists them only for its own project.
    AGENT_HISTORY_PROJECT_KINDS = ('agents.project.granted', 'agents.project.revoke',
                                   'agents.coordinator.grant', 'agents.coordinator.revoke',
                                   'agents.release.grant', 'agents.release.revoke')
    AGENT_HISTORY_DROPPED = ('Older history is no longer kept: the service keeps the last %d audit events '
                             'for all projects together.' % AUDIT_LIMIT)
    AGENT_HISTORY_GRANT_UNKNOWN = ('This agent was given this project before the time of a grant was recorded, so its '
                                   'earlier history is not shown here; its owner sees it on My agents.')

    def _audit_project_grants(self, principal, agent, added, request_id):
        """One ``agents.project.granted`` event per newly granted project: the grant time a
        project's view of the agent's history starts from (kittrial-5bb.365)."""
        for project_id in added:
            event = self.audit(request_id, principal, 'agents.project.granted', 'committed',
                               project_id=project_id, actor=self.agent_actor(agent))
            event.update(agent_id=agent['id'])

    @staticmethod
    def _names_agent(event, agent_id):
        if (event.get('agent_id') == agent_id or agent_id in (event.get('agent_ids') or [])
                or agent_id in (event.get('owner_agent_ids') or [])):
            return True
        reason = event.get('reason') or ''
        return reason == 'agent ' + agent_id or reason.startswith('agent %s:' % agent_id)

    def agent_history(self, principal, agent_id, project_id=None):
        """The agent's history from the audit tail, newest first, at most
        :data:`AGENT_HISTORY_MAX` rows.

        With no ``project_id`` it is the agent's own view (its owner or a superuser, the
        :meth:`_agent_owned` rule; anyone else gets the plain 404 an unknown id gets): every
        committed event about the agent, with each credential's label and the scopes before
        and after. With a ``project_id`` it is that project's view (the route holds
        ``CAP_PROJECT_ADMIN``; an agent not granted the project is the same 404 as
        :meth:`get_project_agent`): no label, no scopes, no other project's events, and only
        events from the time the agent was given THIS project. That time is its newest
        ``agents.project.granted`` event; where none is kept, only events strictly after the
        agent's newest create or update are listed (either could have been the grant), and
        the answer says so. Stored events are never changed.
        """
        with self.store.lock:
            self._refresh_authority(principal)
            if project_id is None:
                agent = self._agent_owned(principal, agent_id)
            else:
                agent = self._agent(agent_id)
                if project_id not in (agent.get('projects') or []):
                    raise not_found('Agent not found')
            events = [(index, event) for index, event in enumerate(self.state['audit'])
                      if event.get('outcome') == 'committed' and event.get('action') in self.AGENT_HISTORY_KINDS
                      and self._names_agent(event, agent_id)]
            notes = []
            if project_id is not None:
                events, note = self._since_project_grant(events, project_id)
                if note:
                    notes.append(note)
            if not any(event.get('action') == 'agents.created' for _index, event in events) and project_id is None:
                notes.append(self.AGENT_HISTORY_DROPPED)
            newest = list(reversed(events))
            shown = newest[:AGENT_HISTORY_MAX]
            names = self.actor_names([event.get('user_id') for _index, event in shown])
            labels = {cid: c.get('label') for cid, c in self.state['credentials'].items()
                      if c.get('agent_id') == agent_id}
            items = [self._history_row(event, names, labels, project_id is None) for _index, event in shown]
            return {'agent': agent_id, 'project': project_id, 'items': items, 'total': len(events),
                    'omitted': max(0, len(events) - len(shown)), 'notes': notes}

    def _since_project_grant(self, events, project_id):
        """The project's view: its own project events, and the rest only since the grant."""
        own = [(i, e) for i, e in events if e.get('action') not in self.AGENT_HISTORY_PROJECT_KINDS
               or e.get('project_id') == project_id]
        grants = [i for i, e in own if e.get('action') == 'agents.project.granted' and e.get('project_id') == project_id]
        if grants:
            return [(i, e) for i, e in own if i >= grants[-1]], None
        # No grant event is kept (a grant made before kittrial-5bb.365, or one the audit cap
        # dropped). An earlier update event does not say which projects it changed, so no
        # point in the log can be shown to follow the grant: nothing is listed, and the
        # answer says why. It can show less, never the agent's history from another project.
        return [], self.AGENT_HISTORY_GRANT_UNKNOWN

    def _history_row(self, event, names, labels, full):
        action = event.get('action')
        row = {'at': event.get('time'), 'kind': self.AGENT_HISTORY_KINDS[action], 'action': action,
               'by': names.get(event.get('user_id')) or event.get('user_id')}
        if event.get('target_credential_id'):
            row['credential'] = event['target_credential_id']
        if event.get('target_credential_ids') is not None:
            row['revoked_count'] = len(event.get('target_credential_ids') or [])
        if action in self.AGENT_HISTORY_PROJECT_KINDS:
            row['project'] = event.get('project_id')
        if full:
            if row.get('credential'):
                # The label is read from the credential record, never stored in the audit
                # (the audit carries no credential payload). A pruned record shows its id only.
                row['label'] = labels.get(row['credential'])
            if event.get('scopes_before') is not None or event.get('scopes_after') is not None:
                row['scopes_before'] = event.get('scopes_before')
                row['scopes_after'] = event.get('scopes_after')
                if event.get('scopes_before') != event.get('scopes_after'):
                    row['kind'] = 'scopes changed'
        return row

    def project_agent_audit(self, project_id):
        """The project audit's agent rows (kittrial-5bb.365): the events of agents whose live
        grant names ``project_id``, cut to the project's view, each tagged with its agent.
        A view at read time: nothing stored is changed or gains a project."""
        with self.store.lock:
            agents = [a for a in self.state['agents'].values() if project_id in (a.get('projects') or [])]
            rows = []
            for agent in agents:
                events = [(index, event) for index, event in enumerate(self.state['audit'])
                          if event.get('outcome') == 'committed' and event.get('action') in self.AGENT_HISTORY_KINDS
                          and self._names_agent(event, agent['id'])]
                events, _note = self._since_project_grant(events, project_id)
                # The project's own events (its grant, its coordinator grants) are already in
                # the project audit under their project; only the agent's other events are added.
                for _index, event in [(i, e) for i, e in events if e.get('project_id') != project_id]:
                    rows.append({'time': event.get('time'), 'action': event.get('action'), 'outcome': 'committed',
                                 'user_id': event.get('user_id'), 'project_id': None, 'reason': None,
                                 'agent': {'id': agent['id'], 'name': agent['name']},
                                 'revoked_count': (len(event.get('target_credential_ids') or [])
                                                   if event.get('target_credential_ids') is not None else None)})
            return rows

    def _agent_last_seen(self, agent):
        stamp = self._agent_activity.get(agent['id'])
        if stamp is not None and self._activity_record(stamp) is not None:
            return now_iso(stamp.raw)
        return agent.get('last_seen_at')

    def agent_view(self, agent, principal, moment=None, *, credential_ids=None, owner_grantable_projects=None,
                   wake_snapshots=None, raw_moment=None, liveness=None):
        """The owner-visible agent record. The path never leaks to anyone else."""
        moment = self._expiry_now() if moment is None else moment
        raw_now = self._raw_now() if raw_moment is None else raw_moment
        if liveness is None:
            rows = self._roster_credentials(agent, credential_ids) if credential_ids is not None else None
            liveness = self._agent_credential_liveness(agent, moment, raw_now, rows=rows)
        owner_sees_path = bool(principal.superuser or
                               principal.user_id == agent['owner'])
        with self._liveness_scope(agent['id'], moment, liveness):
            scopes, source = self.agent_scopes(agent, moment=moment)
            scopes_differ = self.agent_scope_differences(agent, moment=moment)
        view = {
            'id': agent['id'], 'name': agent['name'], 'owner': agent['owner'],
            'owner_display_name': self._owner_name(agent['owner']),
            'tool': agent.get('tool'), 'model': agent.get('model'),
            'model_first_seen_at': agent.get('model_first_seen_at'),
            'machine': agent.get('machine'),
            'notes': agent.get('notes'), 'enabled': bool(agent.get('enabled')),
            'actor': self.agent_actor(agent),
            'projects': list(agent.get('projects') or []),
            # The projects the owner may be granted, as THIS reader may learn them
            # (kittrial-5bb.355): the page greys out the rest and says why. Limited to
            # projects the reader can already see, so another account's unseen
            # memberships are never revealed.
            'owner_grantable_projects': (self._owner_grantable_projects(agent['owner'], principal)
                                         if owner_grantable_projects is None else list(owner_grantable_projects)),
            'created_at': agent.get('created_at'),
            'last_seen_at': self._agent_last_seen(agent),
            # Every credential that works (at most AGENT_MAX_CREDENTIALS) and the newest few that
            # do not; ``working`` says which is which (an expired one is not ``revoked``).
            'credentials': self._agent_credentials_shown(agent, moment=moment, wake_snapshots=wake_snapshots,
                                                         raw_moment=raw_now, liveness=liveness),
            # What the agent may do, which is what a new credential for it carries when no list
            # is sent (kittrial-5bb.208); null when nothing says. ``scopes_source``: ``set`` (kept on
            # the agent record: given when it was made or by a renewal that sent a list),
            # ``inferred`` (an agent made before the record kept them: read from its working
            # credentials, which all carry the same) or ``unknown``.
            'scopes': None if scopes is None else list(scopes),
            'scopes_source': source,
            # The per-agent limit on claimed, undelivered tasks (kittrial-5bb.276): the
            # stored setting, or its default when the owner has not set one. A read
            # and the gate use this one value, so a page cannot show 1 while the
            # service enforces 3.
            'claim_limit': claim_limit.default_limit(agent),
            # The different scope lists its WORKING credentials carry, when they do not all carry
            # the same; else []. A read for whoever reads the agent record: its account, a
            # superuser, and the agent itself on /v1/agents/me. It says only that they differ:
            # an account may have narrowed its agent on purpose and left the older credential.
            'scopes_differ': scopes_differ,
        }
        if principal.via == 'credential':
            for credential in view['credentials']:
                if credential['id'] != principal.credential_id:
                    for field in self.AGENT_CREDENTIAL_WARNING_FIELDS:
                        credential.pop(field, None)
        if agent.get('created_by'):
            view['created_by'] = agent['created_by']
            view['created_by_display_name'] = self._owner_name(agent['created_by'])
        if agent.get('role') in AGENT_ROLES:
            view['role'] = agent['role']
        if owner_sees_path:
            view['working_directory'] = agent.get('working_directory')
        else:
            # Explicit, so a client can tell "hidden from you" from "not set".
            view['working_directory_hidden'] = True
        # kittrial-5bb.387: the projects this agent holds a coordinator grant in, with whether the grant
        # has effect now, so the set-up wizard writes a coordinator AGENT.md. Only for the agent's owner
        # (or a superuser) signed in as a person: never for another member, and never for a credential,
        # the agent's own included. Computed live; only projects the owner is a member of.
        # kittrial-5bb.521: coordinate_grantable_projects lists the unarchived projects on this agent
        # where THIS caller may newly grant coordination in the set-up wizard (the PUT authority checks,
        # plus the agent's owner is a project member so agent_coordinates can report the resulting grant,
        # and no effective grant is already held); empty on credential reads and whenever nothing is
        # wizard-grantable, and never reveals another project's existence.
        if principal.credential_id is None and (principal.superuser or principal.user_id == agent['owner']):
            view['coordinates'] = self.agent_coordinates(agent)
            view['coordinate_grantable_projects'] = self.coordinate_grantable_projects(
                agent, principal, moment=moment)
        else:
            view['coordinate_grantable_projects'] = []
        return view

    def coordinate_grantable_projects(self, agent, principal, moment=None):
        """Unarchived projects on ``agent`` where ``principal`` may newly grant coordination in the set-up wizard (``agent['owner']`` is a project member, no effective grant is already held, and the ``PUT`` coordinator-grant checks pass)."""
        if principal is None or principal.via == 'credential' or principal.credential_id is not None:
            return []
        if not (principal.superuser or principal.user_id == agent.get('owner')):
            return []
        if not agent.get('enabled') or http_authority.is_interviewer_agent(agent):
            return []                     # kittrial-5bb.674 r3: a live interviewer is never offered a grant
        owner_id = agent.get('owner')
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            found = []
            for project_id in sorted({p for p in (agent.get('projects') or ()) if isinstance(p, str)}):
                # Unlike PUT /v1/projects/{pid}/agents/{aid}/coordinator (which allows a superuser
                # owner who is not in memberships[project_id]), the wizard only offers projects the
                # agent's owner is a member of, matching agent_coordinates so a grant given in the
                # wizard is visible on re-read and produces the coordinator's AGENT.md.
                if owner_id not in self.state.get('memberships', {}).get(project_id, {}):
                    continue
                if not self._may_coordinate(project_id, agent):
                    continue
                held = coordinator_grant(self.state, project_id, agent['id'])
                if held is not None and grant_issuer_holds(self.state, project_id, held):
                    continue
                try:
                    project, _ = self._check_authority_locked(principal, project_id, CAP_PROJECT_ADMIN, moment=moment)
                except HttpError:
                    continue
                if isinstance(project, dict) and project.get('archived'):
                    continue
                found.append(project_id)
            return found

    def agent_coordinates(self, agent):
        """``[{project, effective}]``: the agent's coordinator grants in projects its owner is a member of."""
        owner_id = agent.get('owner')
        found = []
        for project_id in sorted(self.state.get('memberships', {})):
            if owner_id not in self.state['memberships'].get(project_id, {}):
                continue
            grant = coordinator_grant(self.state, project_id, agent['id'])
            if grant is None:
                continue
            found.append({'project': project_id,
                          'effective': self._may_coordinate(project_id, agent)
                          and grant_issuer_holds(self.state, project_id, grant)})
        return found

    def project_agent_view(self, agent, project_id=None):
        """The *project-owner* view of an agent active in their project.

        Deliberately narrower than :meth:`agent_view`. A project owner governs
        whether an agent may work in their project, but is not that agent's owner, so
        the response carries identity, attribution and liveness only. The
        ``working_directory`` hint never appears - and neither does
        ``working_directory_hidden``, which would still disclose that a path exists -
        nor do the agent's other project grants or its machine/notes. Credential rows
        expose only id, expiry, working/revoked and the effective warning band, so this owner
        can extend a live key without seeing its label, scopes, path, hash or secret.
        """
        moment = self._expiry_now()
        view = {
            'id': agent['id'],
            'name': agent['name'],
            'owner': agent['owner'],
            'owner_display_name': self._owner_name(agent['owner']),
            'actor': self.agent_actor(agent),
            'enabled': bool(agent.get('enabled')),
            'model': agent.get('model'),
            'model_first_seen_at': agent.get('model_first_seen_at'),
            'last_seen_at': self._agent_last_seen(agent),
        }
        shown = {c['id'] for c in self._agent_credentials_shown(agent, moment=moment)}
        view['credentials'] = [self._shown_expiry(c, moment)
                               for c in self._agent_credentials(agent) if c['id'] in shown]
        if project_id is not None:
            # Whether this agent coordinates THIS project (kittrial-5bb.209): who granted it and
            # when, and whether the grant has effect now (its account must itself be a
            # coordinator or an owner here); null when it holds none.
            view['coordinator'] = self.coordinator_view(project_id, agent)
            # Whether this agent may RECORD A RELEASE here (kittrial-5bb.378): the same
            # shape as the coordinator row, so one panel can show both grants.
            view['release'] = self.release_view(project_id, agent)
        return view

    def coordinator_view(self, project_id, agent):
        grant = coordinator_grant(self.state, project_id, agent['id'])
        if grant is None:
            return None
        account = self._may_coordinate(project_id, agent)
        issuer = grant_issuer_holds(self.state, project_id, grant)
        effective = account and issuer
        owner = self.state['users'].get(agent.get('owner')) or {}
        # Why a grant on record has no effect now; null when it has. One word, for the page.
        why = None if effective else ('agent-disabled' if not agent.get('enabled') else
                                      'account-disabled' if owner.get('disabled') else
                                      'account-role' if not account else 'issuer-role')
        return {'granted_by': grant['granted_by'], 'granted_by_display_name': self._owner_name(grant['granted_by']),
                'granted_at': grant.get('granted_at'), 'effective': effective, 'no_effect_because': why}

    def release_view(self, project_id, agent):
        """Whether this agent may record a release in this project now (kittrial-5bb.378).

        Mirrors :meth:`coordinator_view`, but the grant only takes effect while the
        agent's account still holds ``project.admin`` here (owner, or a superuser). Null
        when the agent holds no release grant.
        """
        grant = release_grant(self.state, project_id, agent['id'])
        if grant is None:
            return None
        account = self._may_release(project_id, agent)
        issuer = grant_issuer_holds(self.state, project_id, grant)
        effective = account and issuer
        owner = self.state['users'].get(agent.get('owner')) or {}
        why = None if effective else ('agent-disabled' if not agent.get('enabled') else
                                      'account-disabled' if owner.get('disabled') else
                                      'account-role' if not account else 'issuer-role')
        return {'granted_by': grant['granted_by'], 'granted_by_display_name': self._owner_name(grant['granted_by']),
                'granted_at': grant.get('granted_at'), 'effective': effective, 'no_effect_because': why}

    def _may_release(self, project_id, agent):
        """Whether the agent's account holds the owner's capabilities in the project now."""
        owner = self.state['users'].get(agent.get('owner')) or {}
        if owner.get('disabled') or not agent.get('enabled'):
            return False
        role = self.state.get('memberships', {}).get(project_id, {}).get(agent.get('owner'))
        return bool(owner.get('superuser')) or CAP_PROJECT_ADMIN in ROLE_CAPABILITIES.get(role, frozenset())

    def coordinators_of(self, principal, project_id):
        """Who coordinates the project, for any reader of it (kittrial-5bb.198). Changes nothing.

        ``people``: the members whose role coordinates (``coordinator`` and ``owner``), with the
        fields :meth:`list_members` gives the same reader. A disabled account is listed as the
        members list lists it; only a reader who administers the project is told so, because
        account state is administrative detail there too. ``agents``: the agents whose grant
        has effect now, by name and account name. A grant on record without effect is left out
        for every reader, and why is said only on the owner's agent panel.
        """
        with self.store.lock:
            self.check_authority(principal, project_id, CAP_READ)
            try:
                self.check_authority(principal, project_id, CAP_PROJECT_ADMIN)
                admin = True
            except HttpError as error:
                if error.status == 401:
                    raise               # a lost session is the caller's 401, never "not an admin" (kittrial-5bb.650.5 r3)
                admin = False
            people = []
            for user_id, role in sorted(self.state['memberships'].get(project_id, {}).items()):
                if CAP_COORDINATE not in ROLE_CAPABILITIES.get(role, frozenset()):
                    continue
                user = self.state['users'].get(user_id) or {}
                item = {'user_id': user_id, 'display_name': user.get('display_name') or user_id, 'role': role}
                if admin:
                    item['disabled'] = bool(user.get('disabled'))
                people.append(item)
            agents = []
            for agent in sorted(self.state['agents'].values(), key=lambda a: a['id']):
                if project_id not in (agent.get('projects') or []):
                    continue
                grant = coordinator_grant(self.state, project_id, agent['id'])
                if grant is None or not self._may_coordinate(project_id, agent) \
                        or not grant_issuer_holds(self.state, project_id, grant):
                    continue
                agents.append({'id': agent['id'], 'name': agent['name'], 'owner_display_name': self._owner_name(agent['owner']),
                               'granted_by_display_name': self._owner_name(grant['granted_by']),
                               'granted_at': grant.get('granted_at')})
            return {'people': people, 'agents': agents}

    def handover_facts(self, project_id, person_id, viewer_agent=None):
        """The raw facts of handing ``project_id`` to ``person_id`` (kittrial-5bb.442). Changes nothing.

        Read in one lock: the person's membership role, every personal agent they own (whether it has the
        project, whether it is switched on, when it last reached the server, its coordinator grant here as
        :meth:`coordinator_view` says it, and its newest report of its own first check here, kittrial-5bb.444),
        and the name of one of their agents whose grant has effect (what
        :meth:`coordinators_of` shows any reader). The route authorizes the reader and ``handover_steps``
        masks these per reader; nothing here is returned to anyone as it is.
        """
        with self.store.lock:
            role = (self.state.get('memberships') or {}).get(project_id, {}).get(person_id)
            agents = []
            for agent in sorted(self.state['agents'].values(), key=lambda a: a['id']):
                if agent.get('owner') != person_id:
                    continue
                has = project_id in (agent.get('projects') or [])
                agents.append({'id': agent['id'], 'name': agent['name'], 'has_project': has,
                               'enabled': bool(agent.get('enabled')), 'last_seen_at': self._agent_last_seen(agent),
                               'coordinator': self.coordinator_view(project_id, agent) if has else None,
                               # Its newest report of its own first check here (kittrial-5bb.444), for step C2.
                               'self_check': self._self_check_for(agent, project_id)})
            effective = next((a['name'] for a in agents if a['coordinator'] and a['coordinator']['effective']), None)
            note = self._handover_current(project_id)
            note_view = None
            if note is not None and note.get('for_person') == person_id:
                note_view = {'version': note['version'], 'written_by_name': self._owner_name(note['written_by']),
                             'written_at': note['written_at'], 'acknowledged': bool(note['acknowledged'])}
            return {'person': person_id, 'name': self._owner_name(person_id), 'member': role is not None,
                    'role': role, 'agents': agents, 'effective_agent': effective, 'viewer_agent': viewer_agent,
                    'note': note_view}

    # -- the hand-over note (kittrial-5bb.443; design COORDINATOR_ONBOARDING_DESIGN §5.2) ---------------------
    #: A project's hand-over note lives in this service's state, ``handover_notes[project] = {versions: [...],
    #: dropped}``. The state is copied whole by the coordination backup's HTTP-state pair and put back whole by
    #: ``admin.py restore-new --restore-http-state``; a kit that does not know the key reads and writes the
    #: state as before and never looks at it.
    HANDOVER_TEXT_MAX = 8000
    HANDOVER_VERSIONS_KEPT = 20

    def _handover_record(self, project_id):
        """The project's note record, or None; damage reads as None (no readable note), never as a note."""
        notes = self.state.get('handover_notes')
        record = notes.get(project_id) if isinstance(notes, dict) else None
        if not isinstance(record, dict) or not isinstance(record.get('versions'), list):
            return None
        # A version is kept only with every field a reader of it uses (the walkthrough, the pointer, the next
        # action, the read and the acknowledgement), so no reader meets a half-valid one (review of
        # kittrial-5bb.443, B1). The versions are the stored dicts themselves: an acknowledgement appends to one.
        good = [v for v in record['versions'] if isinstance(v, dict) and type(v.get('version')) is int
                and isinstance(v.get('text'), str) and isinstance(v.get('for_person'), str)
                and isinstance(v.get('written_by'), str) and isinstance(v.get('written_at'), str)
                and isinstance(v.get('acknowledged'), list) and all(isinstance(a, dict) for a in v['acknowledged'])]
        return dict(record, versions=good) if good else None

    def _handover_current(self, project_id):
        record = self._handover_record(project_id)
        return max(record['versions'], key=lambda v: v['version']) if record else None

    def handover_note(self, project_id):
        """The project's current note with the list of older versions (number, writer, time; no older text)."""
        with self.store.lock:
            record = self._handover_record(project_id)
            if record is None:
                return {'project': project_id, 'note': None, 'older': [], 'dropped': 0}
            current = max(record['versions'], key=lambda v: v['version'])
            return {'project': project_id, 'note': self._handover_view(current),
                    'older': [{'version': v['version'], 'written_by_name': self._owner_name(v['written_by']),
                               'written_at': v.get('written_at')}
                              for v in sorted(record['versions'], key=lambda v: -v['version']) if v is not current],
                    'dropped': record.get('dropped') if type(record.get('dropped')) is int else 0}

    def _handover_view(self, version):
        return {'version': version['version'], 'text': version['text'], 'for_person': version['for_person'],
                'for_person_name': self._owner_name(version['for_person']),
                'written_by': version['written_by'], 'written_by_name': self._owner_name(version['written_by']),
                'written_by_actor': version.get('written_by_actor'), 'written_at': version.get('written_at'),
                'acknowledged': [dict(a) for a in version['acknowledged'] if isinstance(a, dict)]}

    def handover_pointer(self, project_id):
        """What a brief or a next action carries: the note's identity and state, never its text."""
        with self.store.lock:
            current = self._handover_current(project_id)
            if current is None:
                return None
            return {'version': current['version'], 'for_person': current['for_person'],
                    'written_by_name': self._owner_name(current['written_by']), 'written_at': current.get('written_at'),
                    'acknowledged': bool(current['acknowledged'])}

    # -- coordinator notes (kittrial-5bb.447) -------------------------------------------------------------------
    #: Notes from the coordinators of one project to the coordinator role of another, on this installation. They live
    #: in this service's state, ``coordinator_notes = {'notes': [...], 'dropped': {project: count}}``, and never in
    #: either project's tracker, so a note grants its sender nothing in the addressed project. The coordination
    #: backup's HTTP-state pair carries them. The record is shaped so that a later relay between installations
    #: (kittrial-5bb.448) can carry it unchanged: a random id, and ``to.installation`` (null: this installation).
    NOTE_TEXT_MAX = 4000
    #: At most this many notes are kept per addressed project; the oldest settled ones are dropped first.
    NOTES_KEPT = 1000
    #: At most NOTE_RATE notes from one project to another in NOTE_WINDOW seconds; the next is 429 (in memory).
    NOTE_RATE = 30
    NOTE_WINDOW = 3600
    NOTE_ID = re.compile(r'cnote-[0-9a-f]{24}\Z')
    NOTE_SETTLED = ('replied', 'noted')
    #: Member notes (kittrial-5bb.508; docs/design/MEMBER_NOTES_DESIGN.md): at most this many an hour from one
    #: person to one project's coordinators, and this many coordinator replies an hour by one coordinator.
    MEMBER_NOTE_RATE = 10
    MEMBER_REPLY_RATE = 60
    #: The roles that may write to a project's coordinators and read their own threads; a viewer may not.
    MEMBER_NOTE_ROLES = ('contributor', 'coordinator', 'owner')
    MEMBER_THREADS_PAGE = 50
    MEMBER_THREAD_ITEMS = 100

    def _note_store(self, write=False):
        """The notes record; a damaged one reads as empty and refuses a write (503)."""
        record = self.state.get('coordinator_notes')
        if record is None and write:
            record = self.state['coordinator_notes'] = {'notes': [], 'dropped': {}}
        if not isinstance(record, dict) or not isinstance(record.get('notes'), list):
            if write:
                raise HttpError(503, 'unavailable', 'The record of coordinator notes in the service state is damaged '
                                '(it is not an object with a list of notes), so nothing was written. An operator must '
                                'repair the state file')
            return {'notes': [], 'dropped': {}}
        if not isinstance(record.get('dropped'), dict):
            if not write:
                return {'notes': record['notes'], 'dropped': {}}
            record['dropped'] = {}
        return record

    def _note_ok(self, note):
        """Whether a stored note has every field its readers use; damage reads as no note."""
        if not (isinstance(note, dict) and isinstance(note.get('id'), str) and self.NOTE_ID.fullmatch(note['id'])
                and isinstance(note.get('text'), str) and isinstance(note.get('created_at'), str)
                and isinstance(note.get('from'), dict) and isinstance(note['from'].get('project'), str)
                and isinstance(note.get('to'), dict) and isinstance(note['to'].get('project'), str)
                and isinstance(note.get('thread'), str)):
            return False
        settled = note.get('settled')
        if not (settled is None or (isinstance(settled, dict) and settled.get('how') in self.NOTE_SETTLED)):
            return False
        if 'due_at' in note:
            from lane_state import due_moment
            try:
                due_moment(note['due_at'])
            except ValueError:
                return False
        if 'kind' in note:
            # A member note (kittrial-5bb.508): written inside one project, to its coordinator role, or back to
            # the one member whose thread it is. Any other shape is damage and reads as no note.
            to = note['to']
            return (note['kind'] == 'member' and note['from']['project'] == to['project']
                    and to.get('role') in ('coordinator', 'member') and isinstance(note['from'].get('user_id'), str)
                    and (to['role'] == 'coordinator' or isinstance(to.get('user_id'), str)))
        return True

    def _notes(self):
        return [note for note in self._note_store()['notes'] if self._note_ok(note)]

    def note_admit(self, from_project, to_project):
        """Count one note from ``from_project`` to ``to_project`` against the pair's hourly limit, or refuse it with
        429. Every authorized attempt counts, so a flood of any kind is bounded; a 429 does not count, so refusals
        never extend the window. Only the first 429 of a pair in a window is audited (the route skips the rest)."""
        with self.store.lock:
            now = self._now()
            pair = (from_project, to_project)
            recent = [moment for moment in self._note_times.get(pair, []) if moment > now - self.NOTE_WINDOW]
            if len(recent) >= self.NOTE_RATE:
                self._note_times[pair] = recent
                wait = min(self.NOTE_WINDOW, max(1, int(math.ceil(recent[0] + self.NOTE_WINDOW - now))))
                error = throttled('Too many notes from this project to that one: at most %d an hour. Send it again in '
                                  '%d seconds.' % (self.NOTE_RATE, wait))
                error.retry_after = wait
                audited = self._note_throttle_audited.get(pair)
                if audited is not None and now - self.NOTE_WINDOW < audited <= now:
                    error.quiet_audit = True
                else:
                    self._note_throttle_audited[pair] = now
                raise error
            recent.append(now)
            self._note_times[pair] = recent

    def _note_identity(self, principal, project):
        # A HostIdentity is created only by the authenticated private listener. It never
        # confers authority on another service method or on a web request.
        from host_notes import HostIdentity, authorize, Refusal, FORBIDDEN
        if isinstance(principal, HostIdentity):
            if principal.manager is not getattr(self, 'host_notes_manager', None) or principal.request['project'] != project:
                raise Refusal(403, FORBIDDEN)
            authorize(principal.manager.root, principal.request)
            return {'project': project, 'user_id': None, 'agent_id': None, 'kind': 'host',
                    'actor': principal.actor, 'name': principal.principal}
        self._refresh_authority(principal)
        if getattr(self, 'host_notes_manager', None) is not None:
            self.check_authority(principal, project, CAP_COORDINATE)
            if ((self.state.get('memberships') or {}).get(project) or {}).get(principal.user_id) not in ('owner','coordinator'):
                raise forbidden('Coordinator notes require a live project coordinator')
        agent = self.state['agents'].get(principal.agent_id) if principal.agent_id else None
        return {'project': project, 'user_id': principal.user_id, 'agent_id': principal.agent_id,
                'kind': 'agent' if principal.agent_id else 'person', 'actor': principal.actor,
                'name': (agent.get('name') if isinstance(agent, dict) else None) or self._owner_name(principal.user_id)}

    def mark_notes_fetched(self, project, notes, principal=None):
        """A fetch receipt, only after the route has proved the receiving coordinator."""
        if getattr(self, 'host_notes_manager', None) is None:
            return
        from host_notes import state_change, HostIdentity
        with self.store.lock, state_change(self, web=principal is not None and not isinstance(principal, HostIdentity)):
            if principal is not None: self._note_identity(principal,project)
            changed = False
            for view in notes:
                note = next((n for n in self._notes() if n['id'] == view['id'] and n['to']['project'] == project), None)
                if note is None:
                    continue
                delivery = note.setdefault('delivery', {'accepted_at': note['created_at']})
                if not delivery.get('fetched_at'):
                    delivery['fetched_at'] = now_iso(self._now()); changed = True
                view['delivery'] = dict(delivery)
            if changed:
                try:
                    self.store.save()
                except Exception:
                    raise HttpError(503, 'unavailable', 'Coordinator note receipt unavailable; retry later') from None

    def member_note_admit(self, user_id, project, replying=False):
        """Count one member note by ``user_id`` to ``project``'s coordinators (or one coordinator reply) against
        the hourly limit, or refuse it with 429 and Retry-After. Like :meth:`note_admit`: every authorized attempt
        counts, a 429 does not, and only the first 429 of a key in a window is audited."""
        limit = self.MEMBER_REPLY_RATE if replying else self.MEMBER_NOTE_RATE
        with self.store.lock:
            now = self._now()
            key = ('reply' if replying else 'note', user_id, project)
            recent = [moment for moment in self._member_note_times.get(key, []) if moment > now - self.NOTE_WINDOW]
            if len(recent) >= limit:
                self._member_note_times[key] = recent
                wait = min(self.NOTE_WINDOW, max(1, int(math.ceil(recent[0] + self.NOTE_WINDOW - now))))
                error = throttled('Too many %s to this project: at most %d an hour. Send it again in %d seconds.'
                                  % ('replies' if replying else 'notes to its coordinators', limit, wait))
                error.retry_after = wait
                audited = self._member_note_throttle_audited.get(key)
                if audited is not None and now - self.NOTE_WINDOW < audited <= now:
                    error.quiet_audit = True
                else:
                    self._member_note_throttle_audited[key] = now
                raise error
            recent.append(now)
            self._member_note_times[key] = recent

    def _project_role(self, project_id, user_id):
        return ((self.state.get('memberships') or {}).get(project_id) or {}).get(user_id)

    @staticmethod
    def _is_person_session(principal):
        return principal.via != 'credential' and not principal.agent_id

    @staticmethod
    def _mine_in_thread(note, user_id):
        """Whether a member note is part of ``user_id``'s own thread: written by that person to the coordinators,
        or written back to that person. Judged note by note, so another member's thread is never matched."""
        if note.get('kind') != 'member':
            return False
        if note['to'].get('role') == 'member':
            return note['to'].get('user_id') == user_id
        return note['from'].get('kind') == 'person' and note['from'].get('user_id') == user_id

    def member_view(self, note, user_id):
        """A member note as its sender reads it: who wrote it as a kind and a display name only (never an account,
        agent or actor id), its settlement as how and when, and whether it is an unread reply."""
        sender = note['from']
        settled = note.get('settled')
        return {'id': note['id'], 'kind': 'member', 'project': note['to']['project'], 'thread': note['thread'],
                'reply_to': note.get('reply_to'), 'created_at': note['created_at'], 'text': note['text'],
                **({'due_at': note['due_at']} if 'due_at' in note else {}),
                'from': {'kind': sender.get('kind') if sender.get('kind') in ('person', 'agent') else 'person',
                         'name': sender.get('name'), 'project': sender['project'],
                         'you': sender.get('kind') == 'person' and sender.get('user_id') == user_id},
                'to': {'project': note['to']['project'], 'role': note['to']['role']},
                'settled': {'how': settled['how'], 'at': settled.get('at')} if settled else None,
                'unread': note['to']['role'] == 'member' and settled is None}

    def write_member_note(self, principal, project, text, reply_to, mode, *, throttle=True, allow_any_member=False,
                          due_at=None):
        """Keep one member note in ``project`` (kittrial-5bb.508). Returns ``(note, dropped)``.

        ``mode='coordinators'``: a PERSON's session (never an agent's credential) holding contributor, coordinator
        or owner in ``project`` writes to its coordinator role, or follows up in its own thread (``reply_to`` is
        a note of that person's own thread; any other id is the same 404 as a missing one).
        ``mode='member'``: a coordinator (an owner, a coordinator person, or an agent holding an effective
        grant) replies to a member's note; ``reply_to`` is required, the reply is addressed to that member, and it
        settles the thread's earlier notes to the coordinators. Text is 1-NOTE_TEXT_MAX characters of plain text."""
        from review_workflow import plain_text
        from reserved_comments import reserved_match
        with self.store.lock:
            self._refresh_authority(principal)
            role = self._project_role(project, principal.user_id)
            if mode == 'coordinators':
                if not self._is_person_session(principal):
                    raise forbidden('Only a person, signed in, writes to the coordinators of a project; an agent '
                                    'cannot start or continue a member note')
                allowed_roles = (
                    ('owner', 'coordinator', 'contributor', 'viewer')
                    if allow_any_member
                    else self.MEMBER_NOTE_ROLES
                )
                if role not in allowed_roles:
                    raise forbidden('Writing to the coordinators of a project needs the contributor role or above '
                                    'in it; a viewer may only read')
            else:
                if role not in ('owner', 'coordinator'):
                    raise forbidden('Only the coordinators of this project reply to a member note')
                if principal.agent_id:
                    agent = self.state['agents'].get(principal.agent_id)
                    grant = self.coordinator_view(project, agent) if isinstance(agent, dict) else None
                    if not (grant and grant['effective']):
                        raise forbidden('Only the coordinators of this project reply to a member note')
                if reply_to is None:
                    raise invalid('A reply to a member needs reply_to, the id of the note it answers')
            if throttle:
                self.member_note_admit(principal.user_id, project, replying=mode == 'member')
            if not isinstance(text, str) or not text.strip():
                raise invalid('A note must be 1-%d characters of text' % self.NOTE_TEXT_MAX)
            if len(text) > self.NOTE_TEXT_MAX:
                raise invalid('A note is at most %d characters; this one is %d.' % (self.NOTE_TEXT_MAX, len(text)))
            try:
                plain_text(text, 'A note')
            except ValueError as error:
                raise invalid(str(error)) from None
            if reserved_match(text) is not None:
                raise invalid('A note cannot start with a reserved machine-record prefix')
            store = self._note_store(write=True)
            notes = [note for note in store['notes'] if self._note_ok(note)]
            parent = None
            if reply_to is not None:
                parent = next((n for n in notes if n['id'] == reply_to and n.get('kind') == 'member'
                               and n['to']['project'] == project), None)
                if mode == 'member':
                    if parent is not None and (parent['to']['role'] != 'coordinator'
                                               or parent['from'].get('kind') != 'person'):
                        parent = None
                elif parent is not None and not self._mine_in_thread(parent, principal.user_id):
                    parent = None
                if parent is None:
                    raise not_found('There is no note %s in this project' % reply_to)
            now = now_iso(self._now())
            agent = self.state['agents'].get(principal.agent_id) if principal.agent_id else None
            note = {'schema_version': 1, 'id': 'cnote-' + secrets.token_hex(12), 'kind': 'member',
                    'from': {'project': project, 'user_id': principal.user_id, 'agent_id': principal.agent_id,
                             'kind': 'agent' if principal.agent_id else 'person', 'actor': principal.actor,
                             'name': (agent.get('name') if isinstance(agent, dict) else None)
                             or self._owner_name(principal.user_id)},
                    'to': ({'project': project, 'role': 'coordinator', 'installation': None} if mode == 'coordinators'
                           else {'project': project, 'role': 'member', 'user_id': parent['from']['user_id'],
                                 'installation': None}),
                    'text': text, 'reply_to': reply_to, 'thread': parent['thread'] if parent else None,
                    'created_at': now, 'settled': None}
            if due_at is not None:
                note['due_at'] = due_at
            note['thread'] = note['thread'] or note['id']
            settling = []
            if parent is not None and mode == 'member':
                cut = notes.index(parent)
                settling = [n for n in notes[:cut + 1] if n['thread'] == parent['thread'] and n['settled'] is None
                            and n['to']['role'] == 'coordinator' and n.get('kind') == 'member']
            elif parent is not None and parent['to']['role'] == 'member' and parent['settled'] is None:
                settling = [parent]
            for earlier in settling:
                earlier['settled'] = {'by': principal.user_id, 'actor': principal.actor, 'at': now,
                                      'how': 'replied', 'reply': note['id']}
            notes.append(note)
            addressed = [n for n in notes if n['to']['project'] == project]
            excess = max(0, len(addressed) - self.NOTES_KEPT)
            victims = set()
            if excess:
                # Settled first, member notes before the cross-project notes of the coordinators, oldest first.
                order = sorted(addressed, key=lambda n: (n['settled'] is None, n.get('kind') != 'member',
                                                         n['created_at']))
                victims = {n['id'] for n in order[:excess]}
                notes = [n for n in notes if n['id'] not in victims]
            store['notes'] = notes
            if victims:
                dropped = store['dropped'].get(project)
                store['dropped'][project] = (dropped if type(dropped) is int else 0) + len(victims)
            self.store.save()
            return dict(note), len(victims)

    def member_threads_for(self, principal, project):
        """``principal``'s own member threads in ``project``: ``[{thread, unread, updated_at, items}]``, newest
        activity first, items oldest first (at most MEMBER_THREAD_ITEMS newest ones). A person's session holding
        contributor or above only; another member's notes are never matched."""
        with self.store.lock:
            self._refresh_authority(principal)
            if not self._is_person_session(principal):
                raise forbidden('Only a person, signed in, reads their own member threads')
            if self._project_role(project, principal.user_id) not in self.MEMBER_NOTE_ROLES:
                raise forbidden('Reading your threads with the coordinators needs the contributor role or above')
            mine = [n for n in self._notes() if n['to']['project'] == project
                    and self._mine_in_thread(n, principal.user_id)]
        threads = {}
        for note in mine:
            threads.setdefault(note['thread'], []).append(note)
        found = []
        for position, (thread, items) in enumerate(threads.items()):
            # Items stay in the order they were stored: two notes in the same second keep the order they came in.
            found.append({'thread': thread, 'project': project, 'order': position,
                          'unread': sum(1 for n in items if n['to']['role'] == 'member' and n['settled'] is None),
                          'updated_at': items[-1]['created_at'],
                          'items': [self.member_view(n, principal.user_id) for n in items[-self.MEMBER_THREAD_ITEMS:]]})
        found.sort(key=lambda t: (t['updated_at'], t.pop('order')), reverse=True)
        return found

    def my_unread_threads(self, principal):
        """The caller's member threads, in every project where they hold contributor or above now, with an unread
        reply, newest first: ``(threads, more)``, each ``{project, thread, unread, updated_at, items}`` where items
        are the unread replies only. A person's session only; an agent has no threads."""
        if not self._is_person_session(principal):
            return [], False
        with self.store.lock:
            projects = {project for project, members in (self.state.get('memberships') or {}).items()
                        if isinstance(members, dict) and members.get(principal.user_id) in self.MEMBER_NOTE_ROLES}
            unread = [n for n in self._notes() if n.get('kind') == 'member' and n['to']['role'] == 'member'
                      and n['to'].get('user_id') == principal.user_id and n['settled'] is None
                      and n['to']['project'] in projects]
        threads = {}
        for note in unread:
            threads.setdefault((note['to']['project'], note['thread']), []).append(note)
        found = []
        for position, ((project, thread), items) in enumerate(threads.items()):
            found.append({'project': project, 'thread': thread, 'unread': len(items), 'order': position,
                          'updated_at': items[-1]['created_at'],
                          'items': [self.member_view(n, principal.user_id) for n in items]})
        found.sort(key=lambda t: (t['updated_at'], t.pop('order')), reverse=True)
        return found[:self.MEMBER_THREADS_PAGE], len(found) > self.MEMBER_THREADS_PAGE

    def note_is_to_member(self, project_id, note_id, user_id):
        """Whether ``note_id`` is a coordinator's reply to ``user_id`` in ``project_id``. It answers for the
        addressee alone, so it is no oracle for anyone else about whether a note exists."""
        with self.store.lock:
            return any(n['id'] == note_id and n['to']['project'] == project_id and n['to'].get('role') == 'member'
                       and n['to'].get('user_id') == user_id for n in self._notes())

    def write_note(self, principal, from_project, to_project, text, reply_to, linked, unlinked_sentence, *,
                   persist=True, due_at=None):
        """Keep one note from ``from_project``'s coordinator to ``to_project``'s coordinator role.

        The route holds CAP_COORDINATE in ``from_project`` and passes ``linked``, its live program-link check.
        ``text`` is plain text, 1-NOTE_TEXT_MAX characters, never a reserved record prefix. A reply names a note
        addressed to ``from_project`` from ``to_project``, threads to it and settles it. Returns ``(view, dropped)``.
        """
        from review_workflow import plain_text
        from reserved_comments import reserved_match
        if not linked:
            raise not_found(unlinked_sentence)
        if not isinstance(text, str) or not text.strip():
            raise invalid('A note must be 1-%d characters of text' % self.NOTE_TEXT_MAX)
        if len(text) > self.NOTE_TEXT_MAX:
            raise invalid('A note is at most %d characters; this one is %d.' % (self.NOTE_TEXT_MAX, len(text)))
        try:
            plain_text(text, 'A note')
        except ValueError as error:
            raise invalid(str(error)) from None
        if reserved_match(text) is not None:
            raise invalid('A note cannot start with a reserved machine-record prefix')
        from host_notes import state_change, HostIdentity
        with self.store.lock, state_change(self, web=not isinstance(principal, HostIdentity)):
            attribution = self._note_identity(principal, from_project)
            store = self._note_store(write=True)
            notes = [note for note in store['notes'] if self._note_ok(note)]
            parent = None
            if reply_to is not None:
                parent = next((note for note in notes if note['id'] == reply_to), None)
                if (parent is None or parent['to']['project'] != from_project
                        or parent['from']['project'] != to_project):
                    raise not_found('There is no note %s to this project from %s' % (reply_to, to_project))
            manager = getattr(self, 'host_notes_manager', None)
            ready = None
            if manager is not None:
                if sum(n['to']['project'] == to_project and n['settled'] is None for n in notes) >= self.NOTES_KEPT:
                    raise HttpError(503, 'unavailable', 'Coordinator inbox is full; nothing was accepted')
                ready = manager.active(to_project)
            now = now_iso(self._now())
            note = {'schema_version': 1, 'id': 'cnote-' + secrets.token_hex(12),
                    'from': attribution,
                    'to': {'project': to_project, 'role': 'coordinator', 'installation': None},
                    'text': text, 'reply_to': reply_to, 'thread': parent['thread'] if parent else None,
                    'created_at': now, 'settled': None}
            if due_at is not None:
                note['due_at'] = due_at
            note['thread'] = note['thread'] or note['id']
            if parent is not None and parent['settled'] is None:
                parent['settled'] = {'by': principal.user_id or getattr(principal, 'principal', None), 'actor': principal.actor, 'at': now, 'how': 'replied',
                                     'reply': note['id']}
            if manager is not None:
                note['delivery'] = {'accepted_at': now, 'receiver_enrolled': ready}
                if not ready:
                    note['delivery']['warning'] = 'No receiver enrolled; accepted does not mean read'
            notes.append(note)
            addressed = [n for n in notes if n['to']['project'] == to_project]
            excess = max(0, len(addressed) - self.NOTES_KEPT)
            victims = set()
            if excess:
                order = sorted(addressed, key=lambda n: (n['settled'] is None, n['created_at']))
                victims = {n['id'] for n in order[:excess]}
                notes = [n for n in notes if n['id'] not in victims]
            store['notes'] = notes
            if victims:
                dropped = store['dropped'].get(to_project)
                store['dropped'][to_project] = (dropped if type(dropped) is int else 0) + len(victims)
            if persist: self.store.save()
            return dict(note), len(victims)

    def notes_for(self, project_id, box, unsettled_only=False):
        """The notes to ``project_id``'s coordinators (``box='to'``) or sent from it (``'sent'``), newest first."""
        side = 'to' if box == 'to' else 'from'
        with self.store.lock:
            # A note to the coordinators (cross-project or from a member) is the project's inbox (box 'to'); a
            # coordinator's reply to a member is something the project sent (box 'sent'), and is never in the inbox.
            # A member's own note is in the inbox, not in 'sent'.
            found = [dict(note) for note in self._notes() if note[side]['project'] == project_id
                     and (note['to'].get('role') == 'coordinator' if box == 'to'
                          else not (note.get('kind') == 'member' and note['to'].get('role') == 'coordinator'))
                     and (not unsettled_only or note['settled'] is None)]
            dropped = self._note_store()['dropped'].get(project_id) if box == 'to' else None
        found.sort(key=lambda note: (note['created_at'], note['id']), reverse=True)
        return found, dropped if type(dropped) is int else 0

    def settle_note(self, principal, project_id, note_id, *, persist=True):
        """Mark a note to ``project_id`` noted: nothing is owed. A settled one is 409 with how it was settled."""
        from host_notes import state_change, HostIdentity
        with self.store.lock, state_change(self, web=not isinstance(principal, HostIdentity)):
            # Each kind of note keeps its own rule (merge of .508 with the host notes, review of candidate 1105a):
            # a coordinator's reply to a member is settled by that member under .508's rule; every other note,
            # and a missing one, first needs the coordinator identity, so the answer tells a non-coordinator
            # nothing about which notes exist.
            note = next((n for n in self._notes() if n['id'] == note_id and n['to']['project'] == project_id), None)
            if note is not None and note['to'].get('role') == 'member' and not isinstance(principal, HostIdentity):
                self._refresh_authority(principal)
                # A coordinator's reply to a member is read, and marked so, by that member alone, in a person's
                # session (kittrial-5bb.508); to anyone else it is the same 404 as a missing note.
                if (note['to'].get('user_id') != principal.user_id or not self._is_person_session(principal)
                        or self._project_role(project_id, principal.user_id) not in self.MEMBER_NOTE_ROLES):
                    raise not_found('Note not found')
            else:
                self._note_identity(principal, project_id)
                self._note_store(write=True)        # a damaged record answers 503 here, before any 404
                if note is None or note['to'].get('role') == 'member':
                    raise not_found('Note not found')
            self._note_store(write=True)
            if note['settled'] is not None:
                raise conflict('This note is already settled (%s)' % note['settled']['how'],
                               {'settled': dict(note['settled'])})
            note['settled'] = {'by': principal.user_id or getattr(principal, 'principal', None), 'actor': principal.actor, 'at': now_iso(self._now()),
                               'how': 'noted'}
            if persist: self.store.save()
            return dict(note)

    def note_projects(self, principal, moment=None):
        """The projects where ``principal`` coordinates now: a person's owner or coordinator memberships, or an agent's
        projects where its coordinator grant has effect. Each is checked live; at most 50, in order."""
        with self.store.lock:
            if principal.via == 'credential':
                agent = self.state['agents'].get(principal.agent_id) if principal.agent_id else None
                candidates = sorted(agent.get('projects') or []) if isinstance(agent, dict) else []
            else:
                candidates = sorted(project for project, members in (self.state.get('memberships') or {}).items()
                                    if isinstance(members, dict)
                                    and members.get(principal.user_id) in ('owner', 'coordinator'))
        if not candidates:
            return [], False
        moment = self._expiry_now() if moment is None else moment
        found = []
        for project in candidates:
            try:
                self.check_authority(principal, project, CAP_COORDINATE, moment=moment)
            except HttpError:
                continue
            # Review of .447, B2: the account's own role, as the records routes require; a superuser who is only a
            # viewer, or their agent, coordinates nothing here.
            with self.store.lock:
                role = ((self.state.get('memberships') or {}).get(project) or {}).get(principal.user_id)
            if role not in ('owner', 'coordinator'):
                continue
            found.append(project)
        return found[:50], len(found) > 50

    def unsettled_notes_to(self, projects):
        wanted = set(projects)
        with self.store.lock:
            # Only notes to the coordinator role: a coordinator's reply to a member (kittrial-5bb.508) wakes no one.
            found = [dict(note) for note in self._notes() if note['to']['project'] in wanted and note['settled'] is None
                     and note['to'].get('role') == 'coordinator']
        found.sort(key=lambda note: (note['created_at'], note['id']))
        return found

    def handover_notes_to_acknowledge(self, agent_id):
        """``[(project, pointer)]``: the current notes this agent may acknowledge and has not: notes for its own
        person, in projects it has, where it holds an effective coordinator grant (the acknowledge rule)."""
        with self.store.lock:
            agent = self.state['agents'].get(agent_id) if agent_id else None
            if not isinstance(agent, dict):
                return []
            found = []
            for project_id in sorted(agent.get('projects') or []):
                current = self._handover_current(project_id)
                if current is None or current['for_person'] != agent.get('owner') or current['acknowledged']:
                    continue
                grant = self.coordinator_view(project_id, agent)
                if not (grant and grant['effective']):
                    continue
                found.append((project_id, {'version': current['version'], 'for_person': current['for_person'],
                                           'written_by_name': self._owner_name(current['written_by']),
                                           'written_at': current.get('written_at'), 'acknowledged': False}))
            return found

    def write_handover_note(self, principal, project_id, text, for_person):
        """Write a new version (the route holds CAP_COORDINATE). Returns ``(note view, dropped now)``.

        ``text`` is plain text, 1-8000 characters, by the kit's shared rule; it never starts with a reserved
        machine-record prefix. ``for_person`` must be a member. Only the last 20 versions are kept: an older
        one drops off and the record counts how many were dropped (the route audits the count).
        """
        from review_workflow import plain_text
        from reserved_comments import reserved_match
        if not isinstance(text, str) or not text.strip():
            raise invalid('A hand-over note must be 1-%d characters of text' % self.HANDOVER_TEXT_MAX)
        if len(text) > self.HANDOVER_TEXT_MAX:
            raise invalid('A hand-over note is at most %d characters; this one is %d.'
                          % (self.HANDOVER_TEXT_MAX, len(text)))
        try:
            plain_text(text, 'A hand-over note')
        except ValueError as error:
            raise invalid(str(error)) from None
        if reserved_match(text) is not None:
            raise invalid('A hand-over note cannot start with a reserved machine-record prefix')
        if not isinstance(for_person, str) or not for_person:
            raise invalid('for_person must name a member of this project')
        with self.store.lock:
            self._refresh_authority(principal)
            if (self.state.get('memberships') or {}).get(project_id, {}).get(for_person) is None:
                raise invalid('for_person must name a member of this project')
            if 'handover_notes' in self.state and not isinstance(self.state.get('handover_notes'), dict):
                raise HttpError(503, 'unavailable', 'The record of hand-over notes in the service state is damaged '
                                '(it is not an object), so nothing was written. An operator must repair the state file')
            record = self._handover_record(project_id) or {'versions': [], 'dropped': 0}
            number = max((v['version'] for v in record['versions']), default=0) + 1
            version = {'version': number, 'text': text, 'for_person': for_person,
                       'written_by': principal.user_id, 'written_by_actor': principal.actor,
                       'written_at': now_iso(self._now()), 'acknowledged': []}
            versions = sorted(record['versions'], key=lambda v: v['version']) + [version]
            dropped_now = max(0, len(versions) - self.HANDOVER_VERSIONS_KEPT)
            kept = versions[dropped_now:]
            dropped = (record.get('dropped') if type(record.get('dropped')) is int else 0) + dropped_now
            self.state.setdefault('handover_notes', {})[project_id] = {'versions': kept, 'dropped': dropped}
            self.store.save()
            return self._handover_view(version), dropped_now

    def _may_acknowledge(self, principal, project_id, person):
        """Whether ``principal`` acknowledges a note for ``person``: that person by session, or their agent that has
        the project and holds an effective coordinator grant here. The caller holds the store lock."""
        if principal is None:
            return False
        if principal.via == 'credential':
            agent = self.state['agents'].get(principal.agent_id) if principal.agent_id else None
            grant = self.coordinator_view(project_id, agent) if isinstance(agent, dict) else None
            return (isinstance(agent, dict) and agent.get('owner') == person
                    and project_id in (agent.get('projects') or []) and bool(grant and grant['effective']))
        return principal.user_id == person

    def may_acknowledge_handover_note(self, principal, project_id):
        """Whether the current note waits for ``principal``'s acknowledgement: the walkthrough's flag, by the same
        rule the acknowledge route applies (review of kittrial-5bb.443, B2), so the page never offers a refusal."""
        with self.store.lock:
            current = self._handover_current(project_id)
            return (current is not None and not current['acknowledged']
                    and self._may_acknowledge(principal, project_id, current['for_person']))

    def acknowledge_handover_note(self, principal, project_id, version):
        """Acknowledge the CURRENT version: by its person, or by their agent holding an effective grant here.

        An older version is refused (409, naming the current one), so an acknowledgement never lands on text
        its reader did not see.
        """
        if type(version) is not int:
            raise invalid('version must be the number of the note being acknowledged')
        with self.store.lock:
            self._refresh_authority(principal)
            current = self._handover_current(project_id)
            if current is None:
                raise not_found('There is no hand-over note in this project')
            if not self._may_acknowledge(principal, project_id, current['for_person']):
                raise forbidden('Only the person this hand-over note is for, or their agent holding the '
                                'coordinator grant here, acknowledges it')
            if version != current['version']:
                raise conflict('Version %d is not the current hand-over note; version %d is. Read it, then '
                               'acknowledge that one.' % (version, current['version']),
                               {'current_version': current['version']})
            if not any(a.get('by') == principal.user_id and a.get('actor') == principal.actor
                       for a in current['acknowledged'] if isinstance(a, dict)):
                current['acknowledged'].append({'by': principal.user_id, 'actor': principal.actor,
                                                'at': now_iso(self._now())})
                self.store.save()
            return self._handover_view(current)

    # -- the agent's own first check (kittrial-5bb.444; design COORDINATOR_ONBOARDING_DESIGN §5.3) ------------
    #: An agent's reports of its own first check live on its record, ``agent['self_checks']``, newest first. Each
    #: is the agent's claim, labelled with who said it and when: no authority check reads it, no agent read
    #: (``agent_view``) shows it, and only step C2 of the hand-over walkthrough does. The agent records are in this
    #: service's state, so the coordination backup's HTTP-state pair carries them.
    SELF_CHECKS_KEPT = 5
    SELF_CHECK_ROLES = ('coordinator', 'worker', 'unknown')
    #: At most SELF_CHECK_RATE reports per agent in SELF_CHECK_WINDOW seconds; the next is 429 with Retry-After.
    #: Counted in memory, like the account lookups, so a restart starts the count again.
    SELF_CHECK_RATE = 10
    SELF_CHECK_WINDOW = 60

    def _self_check_entry(self, entry):
        """A stored report as written, or None when it is damaged (a damaged one is never shown)."""
        if not (isinstance(entry, dict) and isinstance(entry.get('project'), str)
                and entry.get('sha256_matches') in (True, False, None) and type(entry.get('project_listed')) is bool
                and entry.get('role') in self.SELF_CHECK_ROLES and isinstance(entry.get('reported_at'), str)):
            return None
        return {key: entry[key] for key in ('project', 'sha256_matches', 'project_listed', 'role', 'reported_at')}

    def _self_checks(self, agent):
        kept = agent.get('self_checks')
        return [e for e in map(self._self_check_entry, kept if isinstance(kept, list) else []) if e is not None]

    def self_check_admit(self, principal):
        """Count one report of ``principal``'s agent against the limit, or refuse it with 429.

        Every authorized attempt counts, a refused body too, so a flood of any kind is bounded. A 429 does not
        count, so refusals never extend the window. Only the first 429 of an agent in a window is audited (the
        route's refusal audit skips the rest), so a flood cannot push older history out of the audit trail
        (review of kittrial-5bb.444, B2). The caller holds the store lock across this and
        :meth:`keep_self_check`.
        """
        if principal is None or principal.via != 'credential' or not principal.agent_id:
            raise forbidden('Only an agent reports its own first check, with its own credential')
        with self.store.lock:
            now = self._now()
            recent = [t for t in self._self_check_times.get(principal.agent_id, [])
                      if t > now - self.SELF_CHECK_WINDOW]
            if len(recent) >= self.SELF_CHECK_RATE:
                self._self_check_times[principal.agent_id] = recent
                # Never longer than the window, even when the clock has stepped back.
                wait = min(self.SELF_CHECK_WINDOW, max(1, int(math.ceil(recent[0] + self.SELF_CHECK_WINDOW - now))))
                error = throttled('Too many first-check reports: at most %d a minute. Send it again in %d '
                                  'seconds.' % (self.SELF_CHECK_RATE, wait))
                error.retry_after = wait
                audited = self._self_check_throttle_audited.get(principal.agent_id)
                if audited is not None and now - self.SELF_CHECK_WINDOW < audited <= now:
                    error.quiet_audit = True
                else:
                    self._self_check_throttle_audited[principal.agent_id] = now
                raise error
            recent.append(now)
            self._self_check_times[principal.agent_id] = recent

    def keep_self_check(self, principal, report):
        """Keep one report of the credential's own agent, newest first, at most SELF_CHECKS_KEPT across projects.

        ``report`` is ``{project, sha256_matches, project_listed, role}``, already checked by the route; the time
        is this service's own (``reported_at``), never one the agent sends. The project need not be one the agent
        has: "not listed" is what the report is for, and a report about a project that does not exist is kept and
        shown nowhere, so the answer never says whether a project exists.
        """
        if not AGENT_PROJECT_ID.fullmatch(report['project']):
            raise invalid('project must be a project id')
        with self.store.lock:
            agent = self._agent(principal.agent_id)
            entry = dict(report, reported_at=now_iso(self._now()))
            agent['self_checks'] = [entry] + self._self_checks(agent)[:self.SELF_CHECKS_KEPT - 1]
            self.store.save()
            return entry

    def _self_check_for(self, agent, project_id):
        """The newest report of ``agent`` about ``project_id``, or None."""
        return next((e for e in self._self_checks(agent) if e['project'] == project_id), None)

    # -- program links (kittrial-5bb.446; design PROGRAM_DESIGN §2.2) ------------------------------------------
    def is_person_owner(self, principal, project_id):
        """Whether ``principal`` is a person, by their own web session, whose live role in ``project_id`` is owner
        and whose account is enabled: the only web caller who accepts or retires a program link."""
        if principal is None or principal.via != 'session' or not principal.user_id:
            return False
        with self.store.lock:
            user = self.state['users'].get(principal.user_id)
            return (isinstance(user, dict) and not user.get('disabled')
                    and ((self.state.get('memberships') or {}).get(project_id) or {}).get(principal.user_id) == 'owner')

    def set_program_flag(self, project_id, value):
        """The cached "this project is a program" flag of kittrial-5bb.453 (Q1 at VERIFIED): set by every program
        read and by a web accept or retire of a program key. A stale flag only shows or hides the Program link, so
        it is saved soon and only when it changes."""
        with self.store.lock:
            flags = self.state.setdefault('program_flags', {})
            if bool(flags.get(project_id)) == bool(value):
                return
            if value:
                flags[project_id] = True
            else:
                flags.pop(project_id, None)
        self.store.save_soon('the program menu flag')

    def program_link_people(self, project_ids):
        """``(memberships, users)`` for the live owner check of program links: the roles in ``project_ids`` and each
        account's disabled flag, read in one lock. Nothing else about anyone."""
        import program_links
        with self.store.lock:
            return program_links.link_people(self.state, project_ids)

    def _may_coordinate(self, project_id, agent):
        """Whether the agent's account holds the coordinator's capabilities in the project now."""
        owner = self.state['users'].get(agent.get('owner')) or {}
        if owner.get('disabled') or not agent.get('enabled'):
            return False
        role = self.state.get('memberships', {}).get(project_id, {}).get(agent.get('owner'))
        return bool(owner.get('superuser')) or CAP_COORDINATE in ROLE_CAPABILITIES.get(role, frozenset())

    #: kittrial-5bb.674 (INTERVIEW_LINKS_DESIGN 2.6, I6): what a flagged interviewer agent is refused.
    INTERVIEWER_NO_CREDENTIAL = ('An interviewer agent holds no ordinary credential. Its only credentials are made for '
                                 'one interview each, when its owner consents.')
    INTERVIEWER_NO_PROJECTS = 'An interviewer agent is in no project; its projects cannot be changed.'
    INTERVIEWER_NO_GRANT = 'An interviewer agent takes no coordinator or release grant.'
    INTERVIEWER_NO_EXTENSION = 'An interviewer agent\'s credentials are not extended.'
    #: kittrial-5bb.753: a fenced key (FENCED_SCOPES) on any agent, whoever asks, its owner included.
    FENCED_NO_EXTENSION = 'A credential with a fenced scope is never extended; it ends at its expiry.'
    #: kittrial-5bb.753 r3: a key whose scopes are empty, missing, unknown or of a wrong type. Names no scope.
    UNUSABLE_SCOPES_NO_EXTENSION = ('A credential whose scopes are missing or not recognised is never extended; '
                                    'it ends at its expiry.')
    INTERVIEWER_CREATION = 'An interviewer agent is made with no projects and no scopes.'

    NOT_A_COORDINATOR = ('This agent\'s account is not a coordinator or an owner of this project, so the grant would '
                         'have no effect. Make the account a coordinator first (Members), then grant the agent.')

    def grant_coordinator(self, principal, project_id, agent_id, request_id=None):
        """Let one agent act as coordinator in one project (slice 1b, kittrial-5bb.209).

        The route holds the ``CAP_PROJECT_ADMIN`` boundary: an owner of the project or a
        superuser, never a credential. The agent must be a personal agent granted this
        project (anything else answers like a missing agent, as the other routes here do),
        and its account must itself be a coordinator or an owner of the project: a grant
        that could not take effect is not written.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change a coordinator grant')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(agent_id)
            if agent.get('interviews') is True:
                raise conflict(self.INTERVIEWER_NO_GRANT)             # kittrial-5bb.674 (I6): even on a damaged record
            if project_id not in (agent.get('projects') or []):
                raise not_found('Agent not found')
            if not agent.get('enabled'):
                raise conflict('A disabled agent cannot be granted')
            if not self._may_coordinate(project_id, agent):
                raise conflict(self.NOT_A_COORDINATOR)
            stored = self.state.get('coordinator_grants')
            # An ABSENT key is every installation before its first grant, and the grant below
            # creates it. A key that is there with anything but an object, an explicit null
            # included, is damage (kittrial-5bb.261): null used to pass this check and answer 500.
            if 'coordinator_grants' in self.state and (not isinstance(stored, dict) or not isinstance(stored.get(project_id, {}), dict)):
                raise HttpError(503, 'unavailable',
                                'The record of coordinator grants in the service state is damaged (it is not an object), '
                                'so no grant was written. An operator must repair the state file')
            held = coordinator_grant(self.state, project_id, agent_id)
            # A record whose issuer no longer qualifies is dormant: a current issuer gives it afresh.
            if held is None or not grant_issuer_holds(self.state, project_id, held):
                with self._widening() as change:
                    # Taken back if the save fails: before kittrial-5bb.487 it stayed in memory, unaudited,
                    # authorised approvals at once and became durable with the next unrelated save.
                    change.remember(self.state, 'coordinator_grants')
                    grants = self.state.setdefault('coordinator_grants', {}).setdefault(project_id, {})
                    grants[agent_id] = {'granted_by': principal.user_id, 'granted_at': now_iso(self._now())}
                    change.save()
            return self.project_agent_view(agent, project_id)

    #: How an agent holding the coordinator grant is judged when it approves (kittrial-5bb.438); the
    #: modes and the default live in :mod:`http_authority` (kittrial-5bb.560).
    AGENT_APPROVAL_MODES = http_authority.AGENT_APPROVAL_MODES
    AGENT_APPROVAL_DEFAULT = http_authority.AGENT_APPROVAL_DEFAULT

    def agent_approval(self, project_id):
        """The project's agent-approval setting: ``{'mode', 'set_by', 'set_at', 'set_by_display_name'}``.

        Absent is the default (``by-agent``, nobody set it). A record of any other shape reads as the
        strict ``by-person`` with ``damaged`` true: a damaged setting never lets more through.
        The decision is :func:`http_authority.agent_approval_mode` (kittrial-5bb.560).
        """
        with self.store.lock:
            return http_authority.agent_approval_mode(self.state, project_id)

    def set_agent_approval(self, principal, project_id, mode):
        """Record the project's agent-approval setting (kittrial-5bb.438): who set it and when.

        The route holds the ``CAP_PROJECT_ADMIN`` boundary (an owner of the project or a superuser);
        a credential never changes it, so an agent cannot set the rule that judges its own approvals.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change how agents are judged when they approve')
        if mode not in self.AGENT_APPROVAL_MODES:
            raise invalid("agent_approval must be 'by-agent' or 'by-person'")
        with self.store.lock:
            self._refresh_authority(principal)
            if 'agent_approval' in self.state and not isinstance(self.state.get('agent_approval'), dict):
                raise HttpError(503, 'unavailable',
                                'The record of agent-approval settings in the service state is damaged (it is not '
                                'an object), so nothing was written. An operator must repair the state file')
            if mode == 'by-person':
                # The strict rule narrows: kept if the save fails (kittrial-5bb.487).
                self.state.setdefault('agent_approval', {})[project_id] = {
                    'mode': mode, 'set_by': principal.user_id, 'set_at': now_iso(self._now())}
                self._save_narrowing()
            else:
                with self._widening() as change:
                    change.remember(self.state, 'agent_approval')
                    self.state.setdefault('agent_approval', {})[project_id] = {
                        'mode': mode, 'set_by': principal.user_id, 'set_at': now_iso(self._now())}
                    change.save()
        return self.agent_approval(project_id)

    def auto_nudge(self, project_id):
        """The project's automatic lane nudge setting (kittrial-5bb.514): ``{'enabled', 'set_by', 'set_at', 'set_by_display_name'}``.

        Absent is the default (``False``, nobody set it). A record of any other shape reads as off
        (``enabled: False``) with ``damaged: True``: a damaged setting never types into a lane.
        """
        with self.store.lock:
            stored = self.state.get('auto_nudge')
            entry = stored.get(project_id) if isinstance(stored, dict) else None
            if 'auto_nudge' not in self.state or (isinstance(stored, dict) and project_id not in stored):
                return {'enabled': False, 'set_by': None, 'set_at': None, 'set_by_display_name': None}
            if not isinstance(entry, dict) or type(entry.get('enabled')) is not bool:
                return {'enabled': False, 'set_by': None, 'set_at': None, 'set_by_display_name': None,
                        'damaged': True}
            set_by = entry.get('set_by') if isinstance(entry.get('set_by'), str) else None
            return {'enabled': entry['enabled'], 'set_by': set_by,
                    'set_at': entry.get('set_at') if isinstance(entry.get('set_at'), str) else None,
                    'set_by_display_name': self._owner_name(set_by) if set_by else None}

    def set_wake_threshold(self, principal, project_id, minutes):
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change the wake threshold')
        if type(minutes) is not int or not 1 <= minutes <= 10080:
            raise invalid('minutes must be a whole number from 1 to 10080')
        with self.store.lock:
            self._refresh_authority(principal)
            stored = self.state.get('wake_threshold_minutes', {})
            if not isinstance(stored, dict):
                raise HttpError(503, 'unavailable', 'The wake threshold settings are damaged')
            with self._widening() as change:
                change.remember(self.state, 'wake_threshold_minutes')
                self.state.setdefault('wake_threshold_minutes', {})[project_id] = minutes
                change.save()
            self._idle_wake_feeds.clear()
        return {'minutes': minutes}

    def set_auto_nudge(self, principal, project_id, enabled):
        """Record the project's automatic lane nudge setting (kittrial-5bb.514): who set it and when.

        The route holds the ``CAP_PROJECT_ADMIN`` boundary (an owner of the project or a superuser);
        a credential never changes it, so an agent cannot enable automatic nudging.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change automatic lane nudges')
        if type(enabled) is not bool:
            raise invalid('auto_nudge must be true or false')
        with self.store.lock:
            self._refresh_authority(principal)
            if 'auto_nudge' in self.state and not isinstance(self.state.get('auto_nudge'), dict):
                raise HttpError(503, 'unavailable',
                                'The record of automatic-nudge settings in the service state is damaged (it is not '
                                'an object), so nothing was written. An operator must repair the state file')
            if not enabled:
                self.state.setdefault('auto_nudge', {})[project_id] = {
                    'enabled': False, 'set_by': principal.user_id, 'set_at': now_iso(self._now())}
                self._save_narrowing()
            else:
                with self._widening() as change:
                    change.remember(self.state, 'auto_nudge')
                    self.state.setdefault('auto_nudge', {})[project_id] = {
                        'enabled': True, 'set_by': principal.user_id, 'set_at': now_iso(self._now())}
                    change.save()
        return self.auto_nudge(project_id)

    def other_agent_of_same_person(self, agent_id, name):
        """Whether ``name`` was written by ANOTHER personal agent of the account that owns ``agent_id``:
        :func:`http_authority.other_agent_of_same_person` under the store lock (kittrial-5bb.560)."""
        with self.store.lock:
            return http_authority.other_agent_of_same_person(self.state, agent_id, name)

    def worker_credential_of_same_person(self, agent_id, name, project_id, *, worker_credential_ids=None):
        """Whether ``name`` was written under a WORKER CREDENTIAL of the account that owns ``agent_id``
        (kittrial-5bb.519): :func:`http_authority.worker_credential_of_same_person` under the store lock
        (kittrial-5bb.560)."""
        with self.store.lock:
            return http_authority.worker_credential_of_same_person(
                self.state, agent_id, name, project_id, worker_credential_ids=worker_credential_ids)

    def by_agent_approval(self, project_id, agent_id, author, assignee, names=None, *, credential_ids=None,
                          worker_credential_ids=None):
        """``(setting, decision)``: the project's agent-approval setting and
        :func:`http_authority.by_agent_approval` for agent ``agent_id``, read under ONE hold of the
        store lock against the expiry clock (kittrial-5bb.560)."""
        with self.store.lock:
            return (http_authority.agent_approval_mode(self.state, project_id),
                    http_authority.by_agent_approval(self.state, project_id, agent_id, author, assignee,
                                                     self._expiry_now(), names=names, raw_now=self._raw_now(),
                                                     credential_ids=credential_ids,
                                                     worker_credential_ids=worker_credential_ids,
                                                     legacy_ttl=self.credential_ttl))

    def _end_coordinator_grants(self, agent, project_ids, principal, request_id, reason):
        """Delete the agent's coordinator AND release grants in each of ``project_ids``.

        The ONE place for every way an agent stops being in a project: out of the project,
        out of its coordinators, out of its release grant. A grant must not wait in the
        state for the project to be put back. Caller holds ``store.lock`` and saves. Each
        grant that was there is audited as a revoke in its project, with who did what
        ended it and why. ``release_grants`` (kittrial-5bb.378) is the same family: an
        agent that leaves takes its release authority with it.
        """
        grants = self.state.get('coordinator_grants')
        releases = self.state.get('release_grants')
        ended = []
        for project_id in project_ids:
            held = grants.get(project_id) if isinstance(grants, dict) else None
            if isinstance(held, dict) and agent['id'] in held:
                del held[agent['id']]
                if not held:
                    del grants[project_id]
                ended.append(project_id)
                self.audit(request_id, principal, 'agents.coordinator.revoke', 'committed', project_id=project_id,
                           reason='agent %s: %s' % (agent['id'], reason))
            released = releases.get(project_id) if isinstance(releases, dict) else None
            if isinstance(released, dict) and agent['id'] in released:
                del released[agent['id']]
                if not released:
                    del releases[project_id]
                self.audit(request_id, principal, 'agents.release.revoke', 'committed', project_id=project_id,
                           reason='agent %s: %s' % (agent['id'], reason))
        return ended

    def revoke_coordinator(self, principal, project_id, agent_id, request_id=None):
        """Take the coordinator grant away. From the next request the agent approves nothing here."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change a coordinator grant')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(agent_id)
            grants = self.state.get('coordinator_grants')
            held = grants.get(project_id) if isinstance(grants, dict) else None
            if not isinstance(held, dict) or agent_id not in held:
                raise not_found('Agent not found' if project_id not in (agent.get('projects') or [])
                                else 'This agent holds no coordinator grant in this project')
            del held[agent_id]
            if not held:
                del grants[project_id]
            self._save_narrowing()
            return self.project_agent_view(agent, project_id)

    # -- lane nudges (kittrial-5bb.413; docs/design/LANE_NUDGE_DESIGN.md, kittrial-5bb.409) -------
    NUDGES_DAMAGED = ('The record of lane nudges in the service state is damaged (it is not an object of lists), '
                      'so no nudge was written. An operator must repair the state file')

    def _nudge_records(self, project_id, create=False):
        """The project's ``lane-nudge-v1`` list, newest last. The caller holds ``store.lock``.

        An ABSENT key is every installation before its first nudge; one that is there with anything
        but an object of lists is damage, refused as the coordinator grants are (kittrial-5bb.261).
        """
        stored = self.state.get('nudges')
        if 'nudges' in self.state and (not isinstance(stored, dict)
                                       or not isinstance(stored.get(project_id, []), list)):
            raise HttpError(503, 'unavailable', self.NUDGES_DAMAGED)
        if create:
            return self.state.setdefault('nudges', {}).setdefault(project_id, [])
        return (stored or {}).get(project_id) or []

    def request_nudge(self, principal, project_id, fields, row, request_id=None):
        """Write one nudge request, or answer the open one; ``(public, stored)`` for ``_mutate``.

        Runs inside the route's mutation, after ``coordinate`` was checked live in this project
        (a person with the role, or an agent whose coordinator grant is effective and whose issuer
        still qualifies, kittrial-5bb.410). ``row`` is the lane's row on the board, read by the
        route from the project's own lanes. Order: an agent never nudges its own account's lane; an
        open request for the same lane and message is answered as it is (written and audited once);
        a declared wait needs ``acknowledge_declared_wait``; then the rate limits; then the record
        and one audit event. A refusal writes no record.
        """
        now = self._now()
        lane = fields['lane']
        kind = 'agent' if principal.agent_id else 'person'
        if kind == 'agent':
            mine = set(full_actor_parties(self.state, principal.actor, project_id)) | {principal.user_id}
            theirs = set(full_actor_parties(self.state, lane, project_id))
            if lane == principal.actor or (mine & theirs) - {None}:
                raise forbidden(nudges.OWN_PARTY)
        records = self._nudge_records(project_id)
        nudges.settle(records, now, now_iso, self._carried)
        existing = nudges.pending_for(records, lane, fields['message'], now)
        if existing is not None:
            return self._nudge_answer(existing, True, now)
        snapshot = nudges.declared_wait(row)
        if snapshot is not None and not fields['acknowledge_declared_wait']:
            raise conflict(nudges.waiting_sentence(snapshot))
        wait = nudges.retry_after(records, lane, kind, principal.agent_id, now)
        if wait:
            error = throttled(nudges.RATE_LIMITED % wait)
            error.retry_after = wait
            raise error
        record = nudges.new_record(project_id, fields,
                                   {'kind': kind, 'user_id': principal.user_id, 'agent_id': principal.agent_id},
                                   snapshot, now, now_iso)
        records = self._nudge_records(project_id, create=True)
        records.append(record)
        nudges.settle(records, now, now_iso, self._carried)
        # The audit keeps the closed words and the note, cut where every audit reason is (200).
        self.audit(request_id, principal, 'lanes.nudge.request', 'committed', project_id=project_id,
                   actor=lane, reason=' '.join(part for part in (fields['message'], fields['reason'], fields['note']) if part))
        return self._nudge_answer(record, False, now)

    def _nudge_answer(self, record, coalesced, now):
        answer = {'nudge': nudges.view(nudges.effective(record, now, now_iso, self._carried), self.state['users'],
                                       self.state['agents']), 'coalesced': coalesced}
        return answer, dict(answer)

    def nudge_list(self, project_id, lane=None, limit=20):
        """The project's newest nudge requests, newest first, as the board shows them (no note)."""
        now = self._now()
        with self.store.lock:
            records = [record for record in self._nudge_records(project_id) if isinstance(record, dict)]
            if lane is not None:
                records = [record for record in records if record.get('lane') == lane]
            shown = [nudges.view(nudges.effective(record, now, now_iso, self._carried), self.state['users'], self.state['agents'])
                     for record in reversed(records[-limit:])]
        return {'items': shown, 'total': len(records), 'truncated': len(records) > limit}

    def nudge_views(self, project_id, lanes):
        """The newest nudge of each named lane in this project, for the lanes rows; never raises.

        A damaged record reads as no nudge: the board must not fail because of it.
        """
        wanted = set(lanes)
        now = self._now()
        found = {}
        with self.store.lock:
            try:
                records = self._nudge_records(project_id)
            except HttpError:
                return {}
            for record in reversed(records):
                if isinstance(record, dict) and record.get('lane') in wanted and record['lane'] not in found:
                    found[record['lane']] = nudges.row_view(nudges.view(
                        nudges.effective(record, now, now_iso, self._carried), self.state['users'], self.state['agents']))
        return found

    def carrier_seen_views(self, project_id, lanes):
        """Whether a carrier for each named lane's account sent a heartbeat within ``nudges.CARRIER_WINDOW`` (90 s).

        Uses the slice 2 ``_carrier_registry`` and the same reach rule as :meth:`_carrier_sees` (enabled agent
        granted ``project_id``, live account in ``project_id``, ``full_actor_parties == {user_id}``, and ``lane``
        listed in the heartbeat's ``lanes``). Never raises: a damaged registry reads as ``False``.
        """
        wanted = {lane for lane in lanes if isinstance(lane, str)}
        found = {lane: False for lane in wanted}
        if not wanted:
            return found
        now = self._now()
        with self.store.lock:
            try:
                registry = self._carrier_registry()
            except HttpError:
                return found
            if project_id not in (self.state.get('projects') or {}):
                return found
            parties = {lane: full_actor_parties(self.state, lane, project_id) for lane in wanted}
            agents = self.state.get('agents') if isinstance(self.state.get('agents'), dict) else {}
            for agent_id, entry in registry.items():
                if not isinstance(entry, dict):
                    continue
                seen = entry.get('seen_ts')
                if type(seen) not in (int, float) or not (now - nudges.CARRIER_WINDOW <= seen <= now):
                    continue
                agent = agents.get(agent_id)
                if not isinstance(agent, dict) or not agent.get('enabled') \
                        or project_id not in (agent.get('projects') or []):
                    continue
                user_id = entry.get('user_id') if isinstance(entry.get('user_id'), str) else agent.get('user_id')
                if not isinstance(user_id, str) or not account_in_project(self.state, user_id, project_id):
                    continue
                reached = entry.get('lanes') if isinstance(entry.get('lanes'), list) else ()
                for lane in wanted:
                    if not found[lane] and lane in reached and parties[lane] == {user_id}:
                        found[lane] = True
        return found

    # -- the nudge carrier (kittrial-5bb.415; docs/NUDGE_CARRIER.md) -----------------------------
    CARRIERS_DAMAGED = 'The record of nudge carriers in the service state is damaged (it is not an object).'
    NUDGE_CLOSED = 'This nudge request is closed.'
    NUDGE_GONE = 'Nudge request not found'
    NOT_YOUR_CLAIM = 'This nudge request is not claimed by this carrier.'
    CLAIM_LAPSED = 'The claim has lapsed or the request was taken by another carrier; claim it again.'

    def _carrier_registry(self, create=False):
        stored = self.state.get('nudge_carriers')
        if 'nudge_carriers' in self.state and not isinstance(stored, dict):
            raise HttpError(503, 'unavailable', self.CARRIERS_DAMAGED)
        if create:
            return self.state.setdefault('nudge_carriers', {})
        return stored or {}

    def _carried(self, record, moment):
        """Whether a carrier of this record's lane was heard in the window before ``moment`` (its end).

        Judged from the record's own stamp (``nudges.note_carrier``, written by the heartbeat while the
        request was open), not from the carrier's current entry: a later heartbeat, a cleanup or an
        eviction of the entry, or the account leaving cannot change what was true at the end.
        """
        seen = record.get('carrier_seen_ts')
        return type(seen) in (int, float) and moment - nudges.CARRIER_WINDOW <= seen <= moment

    def _carrier_agent(self, principal):
        """The enabled agent behind a carrier credential, for the caller who holds ``store.lock``."""
        self._refresh_authority(principal)
        agent = self.state['agents'].get(principal.agent_id) if principal.agent_id else None
        if list(principal.scopes) != [NUDGES_SCOPE] or not isinstance(agent, dict) or not agent.get('enabled') \
                or http_authority.is_interviewer_agent(agent):   # the live flag (kittrial-5bb.674 r2)
            raise forbidden('A carrier credential is required')
        return agent

    def wake_transport_enabled(self, kind):
        """Only the service operator can enable Desktop delivery after its canary."""
        return (kind == 'parked' or (kind == 'desktop' and self.desktop_wakes_enabled)
                or (kind == 'inbox' and self.inbox_wakes_enabled))

    def wake_recipient_live(self, enrollment, role=None):
        """A registered actor and carrier still held by their one live project member."""
        pid, actor, owner = (enrollment[key] for key in ('project', 'recipient', 'owner'))
        user = self.state['users'].get(owner)
        carrier = self.state['agents'].get(enrollment['carrier'])
        member = self._project_role(pid, owner)
        if (not isinstance(user, dict) or user.get('disabled') or member not in ROLE_CAPABILITIES
                or not isinstance(carrier, dict) or not carrier.get('enabled') or carrier.get('owner') != owner
                or pid not in (carrier.get('projects') or [])):
            return False
        if actor != owner:
            recipient = self.state['agents'].get(actor)
            if (not isinstance(recipient, dict) or not recipient.get('enabled')
                    or recipient.get('owner') != owner or pid not in (recipient.get('projects') or [])):
                return False
        if role in ('coordinator', 'reviewer'):
            from waits import _AuthorityResolver
            return _AuthorityResolver(pid, authority_state=self.state).matches(actor, role)
        return role not in ('assignee', 'member') or member != 'viewer'

    def live_wake_enrollments(self):
        """Current enrollment bindings, called under the authority store lock."""
        return {key: entry for key, entry in (self.state.get('wake_enrollments') or {}).items()
                if self.wake_recipient_live(entry)}

    def wake_enrollment(self, principal, project, payload):
        import wake_delivery
        self._refresh_authority(principal)
        if not self._is_person_session(principal):
            raise forbidden('A signed-in person manages their own wake enrollment')
        actor, carrier, kind = (payload.get(key) for key in ('recipient', 'carrier', 'kind'))
        if (not isinstance(actor, str) or len(actor) > 160 or not isinstance(carrier, str)
                or len(carrier) > 160 or kind not in ('desktop', 'parked', 'inbox', 'off')):
            raise invalid('Supply a recipient actor, carrier agent and kind desktop, parked, inbox or off')
        uid = payload.get('unix_uid')
        if kind == 'inbox':
            if type(uid) is not int or not 1 <= uid <= 2147483647:
                raise invalid('Inbox enrollment requires a non-root Unix user ID')
        elif 'unix_uid' in payload:
            raise invalid('unix_uid is only for inbox enrollment')
        self.check_authority(principal, project, CAP_READ)
        key = wake_delivery.identity(project, actor, 'enrollment', None, 'recipient')
        entry = {'project': project, 'recipient': actor, 'carrier': carrier, 'owner': principal.user_id, 'kind': kind}
        old = (self.state.get('wake_enrollments') or {}).get(key)
        if not self.wake_recipient_live(entry) or (old is not None and old['owner'] != principal.user_id):
            raise not_found('Wake enrollment not found')
        enrollments = self.live_wake_enrollments()
        if kind == 'inbox':
            if any(other.get('kind') == 'inbox' and other is not old and (
                    (other.get('unix_uid') == uid and other.get('recipient') != actor)
                    or (other.get('recipient') == actor and other.get('unix_uid') != uid))
                   for other in enrollments.values()):
                raise conflict('Inbox actors and Unix users must have one-to-one bindings')
            entry['unix_uid'] = uid
        if kind == 'off':
            if old is not None:
                queue = wake_delivery.Queue(self.state, self._expiry_now())
                queue.observe(project, {actor}, [], allowed=set())
                queue.heartbeats.pop(wake_delivery.identity(project, actor, 'heartbeat', None, 'carrier'), None)
                enrollments.pop(key, None)
                self.state.setdefault('wake_ended_enrollments', {})[key] = {
                    'project': project, 'recipient': actor, 'owner': principal.user_id}
        else:
            project_size = sum(binding['project'] == project for binding in enrollments.values())
            if key not in enrollments and project_size >= wake_delivery.MAX_ENROLLMENTS:
                raise HttpError(503, 'unavailable', 'Wake enrollment quota exhausted')
            enrollments[key] = entry
            self.state.setdefault('wake_ended_enrollments', {}).pop(key, None)
        self.state['wake_enrollments'] = enrollments
        return {'project': project, 'recipient': actor, 'kind': kind}

    def _carrier_sees(self, principal, agent, record):
        """A record this carrier may handle: in a project the agent is granted, for a lane of its own account only."""
        project_id = record.get('project')
        if not isinstance(record, dict) or project_id not in (agent.get('projects') or []) \
                or project_id not in self.state['projects'] \
                or not account_in_project(self.state, principal.user_id, project_id):
            return False
        lane = record.get('lane')
        return isinstance(lane, str) and record.get('message') in nudges.MESSAGES \
            and full_actor_parties(self.state, lane, project_id) == {principal.user_id}

    def _carrier_find(self, principal, agent, nudge_id):
        """``(records, record)`` of the carrier's own, settled to now, or a plain 404."""
        now = self._now()
        for project_id in agent.get('projects') or []:
            records = self._nudge_records(project_id)
            for record in records:
                if isinstance(record, dict) and record.get('id') == nudge_id and self._carrier_sees(principal, agent, record):
                    nudges.settle(records, now, now_iso, self._carried)
                    return records, next(r for r in records if isinstance(r, dict) and r.get('id') == nudge_id), now
        raise not_found(self.NUDGE_GONE)

    def carrier_heartbeat(self, principal, payload):
        """Record that this carrier is up and which lanes it reaches, and stamp the open requests it can carry.

        ``(answer, wrote)``. A beat sooner than ``nudges.CARRIER_MIN_INTERVAL`` after the agent's last accepted
        one is answered with that earlier answer (same ``seen_at``, so visibly not re-stamped) and does no
        scan and no write: ``wrote`` is False. The last accepted time is kept in memory only.
        """
        with self.store.lock:
            agent = self._carrier_agent(principal)
            kind = payload.get('kind')
            if kind not in nudges.CARRIER_KINDS:
                raise invalid('kind must be one of %s' % ', '.join(nudges.CARRIER_KINDS))
            lanes = payload.get('lanes')
            if not isinstance(lanes, list) or len(lanes) > nudges.CARRIER_LANES_MAX or \
                    any(not isinstance(lane, str) or not nudges.LANE_LABEL.fullmatch(lane) for lane in lanes):
                raise invalid('lanes must be a list of at most %d lane actor labels' % nudges.CARRIER_LANES_MAX)
            now = self._now()
            beats = self.__dict__.setdefault('_carrier_beats', {})
            last = beats.get(agent['id'])
            if last is not None and 0 <= now - last[0] < nudges.CARRIER_MIN_INTERVAL:
                return dict(last[1]), False
            registry = self._carrier_registry(create=True)
            registry[agent['id']] = {'kind': kind, 'lanes': sorted(set(lanes)), 'user_id': principal.user_id,
                                     'seen_ts': now, 'seen_at': now_iso(now)}
            # The heartbeat's real effect: every open request of a lane this carrier reaches is stamped.
            for project_id in agent.get('projects') or []:
                for record in self._nudge_records(project_id):
                    if isinstance(record, dict) and record.get('lane') in lanes \
                            and self._carrier_sees(principal, agent, record):
                        nudges.note_carrier(record, now)
            for gone in [key for key, entry in registry.items()
                         if not isinstance(entry, dict) or key not in self.state['agents']
                         or now - (entry.get('seen_ts') if type(entry.get('seen_ts')) in (int, float) else 0) > 86400]:
                del registry[gone]
            while len(registry) > nudges.CARRIERS_MAX:
                del registry[min(registry, key=lambda key: registry[key].get('seen_ts') or 0)]
            answer = {'seen_at': now_iso(now), 'poll_seconds': nudges.CARRIER_POLL,
                      'message_set': nudge_messages.MESSAGE_SET}
            beats[agent['id']] = (now, answer)
            for gone in [key for key in beats if key not in registry]:
                del beats[gone]
        return dict(answer), True

    def carrier_auto_nudge_projects(self, principal):
        """Projects the carrier's agent is granted where ``auto_nudge`` is on and this carrier is fresh."""
        with self.store.lock:
            agent = self._carrier_agent(principal)
            now = self._now()
            entry = self._carrier_registry().get(agent['id'])
            if not isinstance(entry, dict):
                return []
            seen = entry.get('seen_ts')
            if type(seen) not in (int, float) or not (0 <= now - seen <= nudges.CARRIER_WINDOW):
                return []
            reached = entry.get('lanes') if isinstance(entry.get('lanes'), list) else []
            if not reached:
                return []
            projects = []
            for project_id in agent.get('projects') or []:
                if (project_id in self.state['projects']
                        and account_in_project(self.state, principal.user_id, project_id)
                        and self.auto_nudge(project_id)['enabled'] is True):
                    projects.append(project_id)
            return projects

    def evaluate_auto_nudges(self, principal, project_id, lanes_payload, request_id=None):
        """Create eligible automatic ``resume`` nudges for the lanes this carrier reaches in ``project_id``."""
        import lanes as lanes_mod
        with self.store.lock:
            agent = self._carrier_agent(principal)
            if (project_id not in (agent.get('projects') or [])
                    or project_id not in self.state['projects']
                    or not account_in_project(self.state, principal.user_id, project_id)
                    or not self.auto_nudge(project_id)['enabled']):
                return []
            now = self._now()
            entry = self._carrier_registry().get(agent['id'])
            if not isinstance(entry, dict):
                return []
            seen = entry.get('seen_ts')
            if type(seen) not in (int, float) or not (0 <= now - seen <= nudges.CARRIER_WINDOW):
                return []
            reached = set(entry.get('lanes') if isinstance(entry.get('lanes'), list) else ())
            if not reached:
                return []
            records = self._nudge_records(project_id)
            changed = nudges.settle(records, now, now_iso, self._carried)
            all_records = [
                record
                for project_records in (self.state.get('nudges') or {}).values()
                if isinstance(project_records, list)
                for record in project_records
                if isinstance(record, dict)
            ]
            threshold_minutes = lanes_payload.get('idle_threshold_minutes') if isinstance(lanes_payload, dict) else None
            threshold_seconds = (threshold_minutes if isinstance(threshold_minutes, int) and threshold_minutes > 0 else 15) * 60
            created = []
            for row in (lanes_payload.get('items') if isinstance(lanes_payload, dict) else None) or []:
                if not isinstance(row, dict):
                    continue
                actor = row.get('actor') or row.get('lane')
                if not isinstance(actor, str) or actor not in reached:
                    continue
                if full_actor_parties(self.state, actor, project_id) != {principal.user_id}:
                    continue
                if lanes_mod.holder_retired(actor, project=project_id, authority_state=self.state):
                    continue
                if nudges.pending_for(records, actor, 'resume', now) is not None:
                    continue
                if not nudges.auto_allowed(all_records, actor, now):
                    continue
                eligible = nudges.eligible_auto_nudge_entry(row, threshold_seconds, records, actor, now)
                if eligible is None:
                    continue
                fields = {'lane': actor, 'message': 'resume', 'reason': 'stalled-at-prompt', 'note': None}
                record = nudges.new_record(
                    project_id, fields, {'kind': 'auto', 'user_id': None, 'agent_id': None},
                    None, now, now_iso,
                    episode_task=eligible.get('task'),
                    episode_write_at=eligible.get('holder_last_write_at'),
                    episode_started_ts=now - eligible['holder_last_write_seconds'])
                nudges.note_carrier(record, now)
                target = self._nudge_records(project_id, create=True)
                target.append(record)
                records = target
                all_records.append(record)
                created.append(record)
                self.audit(request_id, None, 'lanes.nudge.auto', 'committed',
                           project_id=project_id, actor=actor,
                           reason='resume stalled-at-prompt %s' % eligible.get('task'))
            if created or changed:
                self.store.save()
            return created

    def filter_coordinator_wait_lanes(self, project_id, lanes_payload):
        """Read-only: apply automatic-nudge ``lane-quiet`` withholding from stored records and the board alone."""
        with self.store.lock:
            if not self.auto_nudge(project_id)['enabled'] or not isinstance(lanes_payload, dict):
                return lanes_payload
            now = self._now()
            records = [
                nudges.effective(record, now, now_iso, self._carried)
                for record in self._nudge_records(project_id)
                if isinstance(record, dict)
            ]
            all_records = [
                record
                for project_records in (self.state.get('nudges') or {}).values()
                if isinstance(project_records, list)
                for record in project_records
                if isinstance(record, dict)
            ]
            actors = [
                row.get('actor') or row.get('lane')
                for row in (lanes_payload.get('items') or [])
                if isinstance(row, dict)
            ]
            carried = self.carrier_seen_views(project_id, actors)
            return nudges.withhold_auto_nudge_lanes(
                lanes_payload, records, all_records, carried, now, now_iso,
                users=self.state.get('users') or {},
                agents=self.state.get('agents') or {},
                carried_fn=self._carried)

    def carrier_nudges(self, principal):
        """The carrier's own open requests: ``{id, project, lane, message, message_set}``, nothing else."""
        with self.store.lock:
            agent = self._carrier_agent(principal)
            now = self._now()
            items = []
            for project_id in agent.get('projects') or []:
                for record in self._nudge_records(project_id):
                    if not isinstance(record, dict) or not self._carrier_sees(principal, agent, record):
                        continue
                    shown = nudges.effective(record, now, now_iso, self._carried)
                    if shown['state'] == nudges.PENDING or (
                            shown['state'] == nudges.CLAIMED and shown.get('claimed_by') == agent['id']):
                        items.append({'id': shown['id'], 'project': project_id, 'lane': shown['lane'],
                                      'message': shown['message'], 'message_set': nudge_messages.MESSAGE_SET})
        return {'items': items[:100], 'message_set': nudge_messages.MESSAGE_SET}

    def carrier_claim(self, principal, nudge_id, request_id=None):
        """Lease one open request for two minutes. ``(public, stored)`` for ``_mutate``.

        The requester is judged NOW (:func:`still_coordinates`): one who lost the authority since asking
        has the request ``cancelled`` and nothing is typed.
        """
        agent = self._carrier_agent(principal)
        records, record, now = self._carrier_find(principal, agent, nudge_id)
        project_id = record['project']
        if record['state'] not in nudges.OPEN:
            raise conflict(self.NUDGE_CLOSED)
        if record['state'] == nudges.CLAIMED and record.get('claimed_by') != agent['id']:
            raise conflict('Another carrier holds this nudge request.')
        if not still_coordinates(self.state, record.get('requested_by'), project_id):
            record.update(state=nudges.CANCELLED, outcome_detail=nudges.REQUESTER_LOST, outcome_at=now_iso(now),
                          claimed_by=None, claim_expires_at=None, claim_expires_ts=None)
            self.audit(request_id, principal, 'lanes.nudge.claim', 'rejected', project_id=project_id,
                       actor=record['lane'], reason=nudges.REQUESTER_LOST)
            answer = {'claimed': False, 'state': nudges.CANCELLED, 'nudge': None}
            return answer, dict(answer)
        if record['state'] == nudges.PENDING:
            ends = now + nudges.CLAIM_TTL
            record.update(state=nudges.CLAIMED, claimed_by=agent['id'], claim_expires_ts=ends,
                          claim_expires_at=now_iso(ends))
            self.audit(request_id, principal, 'lanes.nudge.claim', 'committed', project_id=project_id,
                       actor=record['lane'], reason=record['message'])
        answer = {'claimed': True, 'state': record['state'], 'claim_expires_at': record['claim_expires_at'],
                  'nudge': {'id': record['id'], 'project': project_id, 'lane': record['lane'],
                            'message': record['message'], 'message_set': nudge_messages.MESSAGE_SET}}
        return answer, dict(answer)

    def carrier_claim_held(self, principal, nudge_id):
        """For a replayed claim: it stands only while this carrier still holds the lease."""
        with self.store.lock:
            agent = self._carrier_agent(principal)
            records, record, now = self._carrier_find(principal, agent, nudge_id)
            if record['state'] != nudges.CLAIMED or record.get('claimed_by') != agent['id']:
                raise conflict(self.CLAIM_LAPSED)
            return True

    def carrier_outcome(self, principal, nudge_id, payload, request_id=None):
        """Answer a claimed request, once, with a closed outcome. ``(public, stored)`` for ``_mutate``."""
        outcome, detail = payload.get('outcome'), payload.get('detail')
        if outcome not in nudges.OUTCOMES:
            raise invalid('outcome must be one of %s' % ', '.join(nudges.OUTCOMES))
        if (outcome == 'failed') != (detail is not None) or (detail is not None and detail not in nudges.FAILED_DETAILS):
            raise invalid('detail is given with failed only, and is one of %s' % ', '.join(nudges.FAILED_DETAILS))
        agent = self._carrier_agent(principal)
        records, record, now = self._carrier_find(principal, agent, nudge_id)
        if record['state'] != nudges.CLAIMED:
            raise conflict(self.NUDGE_CLOSED if record['state'] != nudges.PENDING
                           else 'Claim this nudge request before answering it.')
        if record.get('claimed_by') != agent['id']:
            raise forbidden(self.NOT_YOUR_CLAIM)
        record.update(state=outcome, outcome_detail=detail, outcome_at=now_iso(now))
        self.audit(request_id, principal, 'lanes.nudge.outcome', 'committed', project_id=record['project'],
                   actor=record['lane'], reason=' '.join(part for part in (outcome, detail) if part))
        answer = {'state': outcome, 'outcome_detail': detail}
        return answer, dict(answer)

    NOT_A_RELEASE_OWNER = ('This agent\'s account is not an owner of this project, so a release grant would '
                           'have no effect. Make the account an owner first (Members), then grant the agent.')

    def grant_release(self, principal, project_id, agent_id, request_id=None):
        """Let one agent record releases in one project (kittrial-5bb.378).

        The route holds the ``CAP_PROJECT_ADMIN`` boundary: an owner of the project or a
        superuser, never a credential. The agent must be a personal agent granted this
        project, enabled, and its account must itself be an owner of the project (or a
        superuser): a release grant that could not take effect is not written. Stored
        under ``release_grants[project][agent]`` beside the coordinator grant; read live
        on every release write, so a revocation or a demotion refuses the next request.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change a release grant')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(agent_id)
            if agent.get('interviews') is True:
                raise conflict(self.INTERVIEWER_NO_GRANT)             # kittrial-5bb.674 (I6): even on a damaged record
            if project_id not in (agent.get('projects') or []):
                raise not_found('Agent not found')
            if not agent.get('enabled'):
                raise conflict('A disabled agent cannot be granted')
            if not self._may_release(project_id, agent):
                raise conflict(self.NOT_A_RELEASE_OWNER)
            stored = self.state.get('release_grants')
            # An ABSENT key is every installation before its first release grant. A key
            # that is there with anything but an object is damage and fails closed.
            if 'release_grants' in self.state and (not isinstance(stored, dict)
                                                   or not isinstance(stored.get(project_id, {}), dict)):
                raise HttpError(503, 'unavailable',
                                'The record of release grants in the service state is damaged (it is not an object), '
                                'so no grant was written. An operator must repair the state file')
            held = release_grant(self.state, project_id, agent_id)
            if held is None or not grant_issuer_holds(self.state, project_id, held):
                with self._widening() as change:
                    change.remember(self.state, 'release_grants')
                    grants = self.state.setdefault('release_grants', {}).setdefault(project_id, {})
                    grants[agent_id] = {'granted_by': principal.user_id, 'granted_at': now_iso(self._now())}
                    change.save()
            return self.project_agent_view(agent, project_id)

    def revoke_release(self, principal, project_id, agent_id, request_id=None):
        """Take the release grant away. From the next request the agent releases nothing here."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change a release grant')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(agent_id)
            grants = self.state.get('release_grants')
            held = grants.get(project_id) if isinstance(grants, dict) else None
            if not isinstance(held, dict) or agent_id not in held:
                raise not_found('Agent not found' if project_id not in (agent.get('projects') or [])
                                else 'This agent holds no release grant in this project')
            del held[agent_id]
            if not held:
                del grants[project_id]
            self._save_narrowing()
            return self.project_agent_view(agent, project_id)

    def list_project_agents(self, principal, project_id):
        """Agents whose live grant names ``project_id`` (owner decision 4).

        Authorization is the route's ``CAP_PROJECT_ADMIN`` check (project owner or
        admin, never a worker/agent credential), so this method only assembles the
        safe :meth:`project_agent_view`.
        """
        with self.store.lock:
            self._refresh_authority(principal)
            agents = [a for a in self.state['agents'].values()
                      if project_id in (a.get('projects') or [])]
            agents.sort(key=lambda a: a['id'])
            return [self.project_agent_view(a, project_id) for a in agents]

    def get_project_agent(self, principal, project_id, agent_id):
        """One agent as its project's owner/admin sees it.

        Like :meth:`list_project_agents`, the route holds the ``CAP_PROJECT_ADMIN``
        boundary. An agent whose grant does not name this project is reported exactly
        like a missing agent, so a project owner cannot probe the wider registry: the
        not-granted case raises the *same* ``Agent not found`` message a nonexistent id
        gets from :meth:`_agent`, and the response body is byte-identical.
        """
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(agent_id)
            if project_id not in (agent.get('projects') or []):
                # One message for every agent 404 on this route: "exists but is not
                # granted here" must be indistinguishable from "no such id".
                raise not_found('Agent not found')
            return self.project_agent_view(agent, project_id)

    def revoke_agent_project(self, principal, project_id, agent_id, request_id=None):
        """Remove one project from an agent's grant (owner decision 4).

        The project owner/admin boundary is the route's ``CAP_PROJECT_ADMIN`` check.
        Only the grant changes: the agent keeps its other projects, its credentials,
        its ``enabled`` state and every control its own owner holds. Because
        :func:`http_authority.decide` reads the *live* grant on every request, the
        agent credential is refused on this project on its next request and the
        project drops out of ``/v1/agents/me/next``.

        An agent whose grant does not name this project is reported exactly like a
        missing agent - both raise the same ``Agent not found`` message, so a project
        owner cannot tell the two apart.

        This revoke is deliberately **not sticky**: it removes one project from the
        agent's grant and nothing more. The agent's own owner still administers it and
        can immediately add this project back (while the owner is still a member of
        it), just as they could grant it directly. Whether a project owner should be
        able to block an agent from being re-granted is an OWNER DECISION that is
        still pending; this method implements no such block.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change an agent grant')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(agent_id)
            projects = list(agent.get('projects') or [])
            if project_id not in projects:
                # Exactly like a missing agent: one message, so a non-participant
                # learns nothing and a project owner cannot probe for the id.
                raise not_found('Agent not found')
            agent['projects'] = [pid for pid in projects if pid != project_id]
            self._end_coordinator_grants(agent, [project_id], principal, request_id,
                                         'a project owner took the agent out of the project')
            self._save_narrowing()
            view = self.project_agent_view(agent, project_id)
        return {'operation': 'agents.project.revoke', 'project': project_id, 'agent': view}

    def agent_setup(self, agent, secret, projects=None):
        """The one-time setup payload. It never contains the secret itself.

        The secret is returned once beside this payload; ``.orchestra/agent.json``
        holds only the server URL, the agent id and the project ids, so the directory
        the agent runs in is safe to keep. The snippet leads with VS Code secret
        storage or the OS credential store (owner decision 9)... superseded by the
        owner's practical update of 2026-09-29: the secret lives in a per-agent curl
        config file in the user profile (:func:`agent_secret_file`), Windows steps
        first, and every call hands curl that file with ``-K``, so no command line
        ever carries the secret (shell history, process list). The environment
        variable remains a secondary fallback.
        """
        server_url = self.public_url
        config = {
            'server_url': server_url,
            'agent_id': agent['id'],
            'projects': list(projects if projects is not None else agent.get('projects') or []),
            'name': agent['name'],
        }
        server = server_url or '<ORCHESTRA_SERVER_URL>'
        secret_file = agent_secret_file(agent['name'])
        snippet = (
            "# 1. Store the secret (once; outside the agent folder, never in Git).\n"
            "#    Windows: open Notepad and paste this one line, with the secret shown once:\n"
            "#      header = \"Authorization: Bearer <YOUR_AGENT_SECRET>\"\n"
            "#    then File > Save As, \"Save as type: All files (*.*)\", file name:\n"
            "#      %(win)s\n"
            "#    macOS/Linux: save the same line to %(posix)s\n"
            "#    in a text editor, then: chmod 600 %(posix)s (mode 600).\n"
            "# 2. Test it (success prints the agent's JSON; 401 means a wrong secret or header\n"
            "#    line; \"cannot read config\" means a wrong file name or a .txt extension):\n"
            "#    PowerShell:  curl.exe -fsS -K \"%(ps)s\" %(me_ps)s\n"
            "#    macOS/Linux: curl -fsS -K %(posix)s %(me_sh)s\n"
            "# 3. In the agent folder (shell shown; the web page can save these files for you):\n"
            "mkdir -p .orchestra\n"
            "cat > %(config_path)s <<'JSON'\n%(config)s\nJSON\n"
            "[ -f .gitignore ] && ! grep -qx '.orchestra/' .gitignore && printf '\\n.orchestra/\\n' >> .gitignore\n"
            "# Every call hands curl the config file (-K), so the secret never reaches a\n"
            "# command line, shell history or the process list:\n"
            "curl -fsS -K %(posix)s %(next_sh)s\n"
            "# Secondary fallback only, for a machine where that file cannot be kept: the\n"
            "# %(env)s environment variable may hold the secret. Never write the secret\n"
            "# on a command line, in the agent folder, in agent.json or in Git.\n"
        ) % {'win': secret_file['windows'], 'ps': secret_file['windows_powershell'],
             'posix': secret_file['posix'], 'config_path': AGENT_CONFIG_PATH,
             # kittrial-5bb.360: the address is single-quoted in every command (nothing in it expands).
             'me_ps': ps_quote(server + '/v1/agents/me'), 'me_sh': sh_quote(server + '/v1/agents/me'),
             'next_sh': sh_quote(server + '/v1/agents/me/next'),
             'config': json.dumps(config, indent=2, sort_keys=True), 'env': AGENT_SECRET_ENV}
        # Where each granted project's repository is, as its owner recorded it
        # (kittrial-5bb.118). A label for the person setting the agent up: it is listed
        # beside the setup text, never inside the commands, and nothing runs it.
        # Read once per project, as today's rule reads it: a stored value that no longer
        # passes is left out (kittrial-5bb.123).
        with self.store.lock:
            readable = ((pid, self.stored_repository(self.state['projects'].get(pid))[0])
                        for pid in config['projects'])
            repositories = [{'project': pid, 'repository': value} for pid, value in readable if value]
        return {
            'config_path': AGENT_CONFIG_PATH,
            'guide_path': AGENT_GUIDE_PATH,
            'gitignore_line': AGENT_GITIGNORE_LINE,
            'config': config,
            'repositories': repositories,
            'repositories_note': self.REPOSITORY_NOTE,
            'config_contains_secret': False,
            'secret_env_var': AGENT_SECRET_ENV,
            'secret_file': secret_file,
            'setup_snippet': snippet,
            'guidance': 'Keep .orchestra/ out of Git. Store the secret, shown once, in a '
                        'per-agent curl config file in your user profile (%s on Windows, '
                        '%s on macOS/Linux, mode 600) holding one line: header = '
                        '"Authorization: Bearer <secret>". Every call hands curl that file '
                        'with -K, so the secret never appears on a command line, in the '
                        'agent folder or in Git. The %s environment variable is only a '
                        'secondary fallback. The secret is shown only once.'
                        % (secret_file['windows'], secret_file['posix'], AGENT_SECRET_ENV),
        }

    def agent_scope_differences(self, agent, moment=None, *, credentials=None):
        """The distinct scope lists of an agent's working credentials, when there is more than one."""
        moment = self._expiry_now() if moment is None else moment
        liveness = self._active_liveness(agent.get('id'), moment) if credentials is None else None
        if liveness is not None:
            live_creds = [credential for credential, is_live in liveness if is_live]
        else:
            raw_now = self._raw_now()
            rows = self._agent_credentials(agent) if credentials is None else credentials
            live_creds = [credential for credential in rows
                          if self._credential_live(credential, moment, raw_moment=raw_now)]
        lists = {tuple(scope for scope in CREDENTIAL_SCOPES if scope in (credential.get('scopes') or ()))
                 for credential in live_creds}
        return [list(item) for item in sorted(lists)] if len(lists) > 1 else []

    #: Said when nothing says what the agent may do. The page then asks its account to choose.
    SCOPES_NEEDED = ('Nothing says what this agent may do: its record holds no scopes, and its credentials '
                     'that still work do not say (there is none, or they do not all allow the same). Send the '
                     'scopes it should have, for example "scopes": ["read"] for an agent that only reads')
    SCOPES_OWNER_REQUIRED = ('Only this agent\'s own account may choose or confirm its scopes '
                             'when they are unknown or inferred. Ask that account before issuing a new secret.')

    @staticmethod
    def _credential_label(label):
        """Optional display text, never an arbitrary JSON value or unbounded payload."""
        if label is None:
            return None
        if not isinstance(label, str) or len(label) > 64 or any(not c.isprintable() for c in label):
            raise invalid('Credential label must be at most 64 printable characters')
        return label.strip() or None

    @contextmanager
    def _agent_credential_transaction(self, agent, *, rollback=True):
        """Hold the HTTP credential boundary through state save and receipt commit.

        Caller holds store.lock. Snapshot only this agent's records and the audit's
        append position; retention waits until the boundary exits. The yielded callback
        marks a successful state save, after which a receipt failure must not undo it.
        Revocation deliberately keeps its effect if saving fails.
        """
        previous_agent = copy.deepcopy(agent)
        credentials = copy.deepcopy({key: value for key, value in self.state['credentials'].items()
                                     if value.get('agent_id') == agent['id']})
        tokens = {value['token_hash']: key for key, value in credentials.items()}
        audit_start = len(self.state['audit'])
        unsaved = self.store.unsaved_since
        saved = [False]
        def state_saved():
            saved[0] = True
        self._audit_defer_trim += 1
        try:
            yield state_saved
        except BaseException as error:
            if not saved[0] and rollback:
                # Inspect only this operation's appended entries, never the old audit.
                refusals = [event for event in self.state['audit'][audit_start:]
                            if event.get('outcome') in ('denied', 'rejected')]
                for key, value in list(self.state['credentials'].items()):
                    if value.get('agent_id') == agent['id']:
                        self.state['credential_tokens'].pop(value.get('token_hash'), None)
                        del self.state['credentials'][key]
                self.state['credentials'].update(credentials)
                self.state['credential_tokens'].update(tokens)
                del self.state['audit'][audit_start:]
                self.state['audit'].extend(refusals)
                agent.clear()
                agent.update(previous_agent)
                if refusals:
                    # A refusal save may have flushed earlier pending state, or may
                    # itself be pending. Keep its actual result through rollback.
                    if not isinstance(error, HttpError) and self.store.unsaved_since is None:
                        self.store.unsaved_since = self.store.clock()
                else:
                    self.store.unsaved_since = unsaved
            elif not saved[0] and not isinstance(error, HttpError):
                # A revocation that could not be saved keeps its effect; its event says so, as a kept
                # narrowing's does everywhere else (review of kittrial-5bb.487 F4a). The next save
                # writes both.
                for event in self.state['audit'][audit_start:]:
                    if event.get('outcome') == 'committed' and event.get('action') == 'agents.credentials.revoked':
                        event['outcome'] = 'committed-unsaved'
                if self.store.unsaved_since is None:
                    self.store.unsaved_since = self.store.clock()
            raise
        finally:
            self._audit_defer_trim -= 1
            if not self._audit_defer_trim and len(self.state['audit']) > AUDIT_LIMIT:
                del self.state['audit'][:len(self.state['audit']) - AUDIT_LIMIT]

    def _audit_agent_credential(self, principal, agent, credential, action, before, request_id):
        """Metadata independent of credential pruning, within fixed audit retention. The event is
        returned, so a caller may name one more fact on it."""
        after = self.agent_scopes(agent)
        event = self.audit(request_id, principal, action, 'committed', actor=self.agent_actor(agent))
        event.update(agent_id=agent['id'], target_credential_id=credential['id'],
                     credential_scopes=list(credential['scopes']),
                     scopes_before=None if before[0] is None else list(before[0]),
                     scopes_after=None if after[0] is None else list(after[0]),
                     scopes_source_before=before[1], scopes_source_after=after[1])
        return event

    def _issue_agent_credential_locked(self, principal, agent, scopes=None, label=None, expiry=None, moment=None):
        """Create one agent credential. Caller holds ``store.lock`` and has authorized.

        With no list it carries exactly what the agent has (:meth:`agent_scopes`), and where
        nothing says what that is, it is refused with a sentence that asks for the list. A
        list sets what the agent has from now on. Only its own account may confirm
        inferred or unknown scopes, with or without a list. Once confirmed, another
        authorized account may narrow them, but widening remains owner-only.
        """
        if agent.get('interviews') is True:
            # kittrial-5bb.674 (I6, rollback-claim): an interviewer agent never holds an ordinary credential. Its only
            # credentials are per-interview fenced ones, made when its owner consents.
            raise conflict(self.INTERVIEWER_NO_CREDENTIAL)
        moment = self._expiry_now() if moment is None else moment
        requested = self._scope_names(scopes)
        if requested and VERIFY_SCOPE in requested:
            raise invalid('The verify scope belongs to a dedicated project verifier credential, not a personal agent')
        label = self._credential_label(label)
        has, source = self.agent_scopes(agent, moment=moment)
        if requested is not None and source in ('inferred', 'unknown') and principal.user_id != agent['owner']:
            raise forbidden(self.SCOPES_OWNER_REQUIRED)
        if requested is None:
            if has is None:
                message = self.SCOPES_NEEDED if principal.user_id == agent['owner'] else self.SCOPES_OWNER_REQUIRED
                raise conflict(message, {'scopes_needed': True})
            if source == 'inferred' and principal.user_id != agent['owner']:
                raise conflict('These scopes are inferred from working credentials, not confirmed. '
                               'Only the agent\'s own account may confirm them.',
                               {'scopes_needed': True})
        else:
            more = [scope for scope in CREDENTIAL_SCOPES if scope in requested and scope not in (has or ())]
            if more and principal.user_id != agent['owner']:
                raise forbidden('This agent has %s. Only its own account may give it more (asked for beyond that: %s)'
                                % (', '.join(has) if has else 'no scopes on record', ', '.join(more)))
        # Twenty that still work. A revoked or expired credential is not counted: counted,
        # the twentieth renewal of an agent was refused for good.
        expiry = self._agent_expiry_metadata(moment) if expiry is None else expiry
        if sum(1 for credential in self._agent_credentials(agent)
               if self._credential_live(credential, moment)) >= AGENT_MAX_CREDENTIALS:
            raise conflict('An agent may hold at most %d credentials that still work; revoke one first'
                           % AGENT_MAX_CREDENTIALS)
        if requested is not None:
            agent['scopes'], agent['scopes_source'] = list(requested), 'set'
        elif source == 'inferred':
            agent['scopes'], agent['scopes_source'] = list(has), 'set'
        requested = tuple(agent['scopes'])
        secret = new_token()
        credential = {
            'id': 'cred_' + secrets.token_hex(8),
            'user_id': agent['owner'],
            'project_id': None,
            'agent_id': agent['id'],
            'label': label or ('agent:%s' % agent['name'])[:64],
            'scopes': list(requested),
            'actor': self.agent_actor(agent),
            'token_hash': token_hash(secret),
            'created_at': now_iso(self._now()),
            'last_used': None,
            'revoked': False,
        }
        credential.update(expiry)
        self.state['credentials'][credential['id']] = credential
        self.state['credential_tokens'][token_hash(secret)] = credential['id']
        self._credential_issue_seq = getattr(self, '_credential_issue_seq', 0) + 1
        self._prune_agent_credentials(agent, moment=moment)
        agent.pop('last_credential_end_unknown', None)
        return credential, secret

    def agent_creation_owner(self, principal, owner, moment=None):
        """Resolve a real enabled account before inspecting any target grants."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to create an agent')
        with self.store.lock:
            self.check_authority(principal, None, CAP_AGENTS, moment=moment)
            if not isinstance(owner, str) or not owner:
                raise invalid('owner must be an account id')
            if owner != principal.user_id and not principal.superuser:
                raise forbidden('Only a superuser may create an agent for another account')
            user = self._user(owner)
            if user.get('disabled'):
                raise conflict('A disabled account cannot receive an agent')
            return owner

    @staticmethod
    def _apply_agent_model(agent, model, moment_iso, tool=None):
        """Record an agent's current model, first-seen date and bounded model history (kittrial-5bb.650.4).

        Clearing the model (``model is None``) records WHEN: the history ends with a dated clear
        (``cleared``), so an undeclared delivery after it is the unspecified bucket for that
        interval and never credited to the cleared model, while records before the clear keep
        theirs (the review's time-correct attribution rule). A model set again after a clear is
        a new first-seen date.
        """
        import agent_scores
        harness = agent.get('tool') if tool is None else tool
        harness = harness or None
        history = [dict(entry) for entry in (agent.get('model_history') or ()) if isinstance(entry, dict)]
        if model is None:
            agent['model'] = None
            agent['model_first_seen_at'] = None
            if not history or history[-1].get('cleared') is not True:
                history.append({'model': None, 'normalized_model': None, 'harness': harness,
                                'first_seen_at': moment_iso, 'cleared': True})
                if len(history) > AGENT_MODEL_HISTORY_MAX:
                    history = history[-AGENT_MODEL_HISTORY_MAX:]
                agent['model_history'] = history
            return
        norm = agent_scores.model_key(model)
        if history and history[-1].get('normalized_model') == norm and history[-1].get('harness') == harness:
            first_seen = history[-1].get('first_seen_at') or moment_iso
        else:
            first_seen = moment_iso
            history.append({
                'model': model,
                'normalized_model': norm,
                'harness': harness,
                'first_seen_at': first_seen,
            })
            if len(history) > AGENT_MODEL_HISTORY_MAX:
                history = history[-AGENT_MODEL_HISTORY_MAX:]
            agent['model_history'] = history
        agent['model'] = model
        agent['model_first_seen_at'] = first_seen

    def agent_own_actors(self, principal, project_id=None):
        """Actor names belonging to ``principal`` for ``scope='own'`` score reads (kittrial-5bb.650.4)."""
        if principal is None:
            return set()
        if principal.via == 'credential':
            return {name for name in (principal.actor,) if isinstance(name, str) and name}
        actors = {name for name in (principal.actor, principal.user_id) if isinstance(name, str) and name}
        with self.store.lock:
            for agent in (self.state.get('agents') or {}).values():
                if not isinstance(agent, dict) or agent.get('owner') != principal.user_id:
                    continue
                if project_id is not None and project_id not in (agent.get('projects') or ()):
                    continue
                actors.add(self.agent_actor(agent))
        return actors

    def create_agent(self, principal, *, name, tool=None, model=None, working_directory=None,
                     machine=None, notes=None, projects=None, scopes=None,
                     request_id=None, owner=None, claim_limit=None, role=None, interviews=False):
        """Create an owner-bound agent and its first (one-time) credential.

        ``interviews=True`` (kittrial-5bb.674, INTERVIEW_LINKS_DESIGN 2.6) makes a FLAGGED interviewer agent instead:
        set only here, by a person's session, with no project, no scopes and NO credential (its only credentials are
        per-interview ones, made when its owner consents to an assignment)."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to create an agent')
        if not isinstance(interviews, bool):
            raise invalid('interviews must be true or false')
        clean_name = self._agent_name(name)
        tool = self._agent_text(tool, 'tool', AGENT_TOOL_MAX)
        model = self._agent_text(model, 'model', AGENT_MODEL_MAX)
        working_directory = self._agent_working_directory(working_directory, allow_empty=True)
        machine = self._agent_text(machine, 'machine', AGENT_MACHINE_MAX)
        notes = self._agent_text(notes, 'notes', AGENT_NOTES_MAX)
        clean_role = validate_agent_role(role)
        with self.store.lock:
            moment = self._expiry_now()
            self._refresh_authority(principal, moment=moment)
            owner_id = self.agent_creation_owner(principal, principal.user_id if owner is None else owner, moment=moment)
            owned = [a for a in self.state['agents'].values()
                     if a['owner'] == owner_id]
            if len(owned) >= AGENT_MAX_PER_OWNER:
                raise conflict('At most %d agents per account' % AGENT_MAX_PER_OWNER)
            self._check_agent_file_name(owner_id, clean_name)
            if interviews:
                return self._create_interviewer_agent(principal, owner_id, clean_name, tool, working_directory,
                                                      machine, notes, projects, scopes, claim_limit, clean_role,
                                                      request_id, moment, model=model)
            granted = self._agent_projects(principal, projects, owner_id=owner_id)
            # What the agent may do is kept on its record from here on (kittrial-5bb.208): the
            # list asked for, or the default. Judged before anything is written.
            made_with = self._scope_names(scopes) or tuple(AGENT_DEFAULT_SCOPES)
            if VERIFY_SCOPE in made_with:
                raise invalid('The verify scope belongs to a dedicated project verifier credential, not a personal agent')
            expiry = self._agent_expiry_metadata(moment)
            agent_id = 'agent_' + secrets.token_hex(8)
            created_at = now_iso(self._now())
            agent = {
                'id': agent_id, 'name': clean_name, 'owner': owner_id,
                'created_by': principal.user_id,
                'tool': tool, 'model': None, 'model_first_seen_at': None, 'model_history': [],
                'working_directory': working_directory,
                'machine': machine, 'notes': notes, 'enabled': True,
                'projects': granted, 'created_at': created_at,
                # The per-agent claim limit (kittrial-5bb.276): one undelivered claim
                # by default, editable by the owner.
                'claim_limit': (CLAIM_LIMIT_DEFAULT if claim_limit is None
                                else validate_claim_limit(claim_limit)),
                'last_seen_at': None,
                'scopes': list(made_with), 'scopes_source': 'set',
            }
            if model is not None:
                self._apply_agent_model(agent, model, created_at, tool=tool)
            if clean_role is not None:
                agent['role'] = clean_role
            with self._widening() as change:
                # The new agent and its first credential are taken back if this cannot be saved
                # (kittrial-5bb.487); its one-time secret was never handed out.
                change.created(self.state['agents'], agent_id)
                self.state['agents'][agent_id] = agent
                # The grants first, so a project's view of the history includes the first credential.
                self._audit_project_grants(principal, agent, list(granted or []), request_id)
                credential, secret = self._issue_agent_credential_locked(principal, agent, expiry=expiry, moment=moment)
                change.created(self.state['credentials'], credential['id'])
                change.created(self.state['credential_tokens'], credential['token_hash'])
                self._audit_agent_credential(principal, agent, credential, 'agents.credentials.issued',
                                             self.agent_scopes(agent, moment=moment), request_id)
                event = self.audit(request_id, principal, 'agents.created', 'committed',
                                   actor=self.agent_actor(agent))
                event.update(agent_id=agent_id, owner_id=owner_id, created_by=principal.user_id)
                change.save()
            # The one-time secret travels only in this response.
            public = {
                'operation': 'agents.create',
                'agent': self.agent_view(agent, principal, moment=moment),
                'credential': dict(self.credential_view(credential, moment=moment), secret=secret,
                                   secret_available=True),
                'setup': self.agent_setup(agent, secret),
                'secret_available': True,
            }
        return public

    def _create_interviewer_agent(self, principal, owner_id, clean_name, tool, working_directory, machine, notes,
                                  projects, scopes, claim_limit, clean_role, request_id, moment, model=None):
        """The credentialless creation branch (kittrial-5bb.674; INTERVIEW_LINKS_DESIGN 2.6 [should-1 (1)]). Caller holds
        ``store.lock``. No credential is issued here or ever by an ordinary path (_issue_agent_credential_locked
        refuses one), so ``credential`` and ``setup`` are null and no secret is available."""
        if projects or scopes is not None:
            raise invalid(self.INTERVIEWER_CREATION)
        agent_id = 'agent_' + secrets.token_hex(8)
        created_at = now_iso(self._now())
        agent = {
            'id': agent_id, 'name': clean_name, 'owner': owner_id, 'created_by': principal.user_id,
            # rc 01a26f83 R4-01: the model fields an ordinary agent starts with, and the same initialisation.
            'tool': tool, 'model': None, 'model_first_seen_at': None, 'model_history': [],
            'working_directory': working_directory, 'machine': machine, 'notes': notes,
            'enabled': True, 'projects': [], 'created_at': created_at,
            'claim_limit': CLAIM_LIMIT_DEFAULT if claim_limit is None else validate_claim_limit(claim_limit),
            'last_seen_at': None, 'scopes': [], 'scopes_source': 'set', 'interviews': True,
        }
        if model is not None:
            self._apply_agent_model(agent, model, created_at, tool=tool)
        if clean_role is not None:
            agent['role'] = clean_role
        with self._widening() as change:
            change.created(self.state['agents'], agent_id)
            self.state['agents'][agent_id] = agent
            event = self.audit(request_id, principal, 'agents.created', 'committed', actor=self.agent_actor(agent))
            event.update(agent_id=agent_id, owner_id=owner_id, created_by=principal.user_id, interviewer=True)
            change.save()
        return {'operation': 'agents.create', 'agent': self.agent_view(agent, principal, moment=moment),
                'credential': None, 'setup': None, 'secret_available': False}

    def list_agents(self, principal, moment=None, *, wake_snapshots=None):
        """Agents the principal may administer: its own, or every agent for a superuser."""
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            raw_now = self._raw_now()
            self._refresh_authority(principal, moment=moment)
            agents = [a for a in self.state['agents'].values()
                      if principal.superuser or a['owner'] == principal.user_id]
            agents.sort(key=lambda a: a['id'])
            issue_seq = getattr(self, '_credential_issue_seq', 0)
            credential_ids = self._roster_credential_ids(agents)
            if getattr(self, '_credential_issue_seq', 0) != issue_seq:
                credential_ids = self._roster_credential_ids(agents)
            return self._roster_views(agents, principal, credential_ids, moment,
                                      wake_snapshots=wake_snapshots, raw_moment=raw_now)

    def _roster_views(self, agents, principal, credential_ids, moment, *,
                      wake_snapshots=None, raw_moment=None, liveness_by_agent=None):
        """Build cards while the roster lock holds the same membership and owners."""
        if not agents:
            return []
        visible = self._visible_project_ids(principal)
        allowances = {owner: self._owner_grantable_projects(owner, principal, visible_projects=visible)
                      for owner in {a['owner'] for a in agents}}
        return [self.agent_view(agent, principal, moment=moment, credential_ids=credential_ids[agent['id']],
                                owner_grantable_projects=allowances[agent['owner']],
                                wake_snapshots=wake_snapshots, raw_moment=raw_moment,
                                liveness=liveness_by_agent.get(agent['id']) if liveness_by_agent else None)
                for agent in agents]

    def agent_page(self, principal, offset, limit, *, unconfirmed=False, moment=None, grouped=None, wake_snapshots=None):
        """Select a bounded page and return its credential IDs and worker namespace index.

        ``grouped`` (kittrial-5bb.592 r7): a dict the caller keeps across two calls for one request. The first call
        stores its credential grouping there; a second call (the page taken again after the final authority check)
        reuses it, scanning the credential store only for an agent the first did not see, so a page load stays at
        one scan (PM condition f, .596's pin)."""
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            raw_now = self._raw_now()
            self._refresh_authority(principal, moment=moment)
            agents = [a for a in self.state['agents'].values()
                      if principal.superuser or a['owner'] == principal.user_id]
            multiple_owners = len({a['owner'] for a in agents}) > 1
            if grouped is not None and isinstance(grouped.get('credential_ids'), dict):
                credential_ids = dict(grouped['credential_ids'])
                missing = [a for a in agents if a['id'] not in credential_ids]
                if missing:
                    issue_seq = getattr(self, '_credential_issue_seq', 0)
                    credential_ids.update(self._roster_credential_ids(missing))
                    if getattr(self, '_credential_issue_seq', 0) != issue_seq:
                        credential_ids.update(self._roster_credential_ids(missing))
            else:
                # The one full scan also builds the worker namespace index (main, release 1203g).
                worker_ids = {}
                issue_seq = getattr(self, '_credential_issue_seq', 0)
                credential_ids = self._roster_credential_ids(agents, worker_ids=worker_ids)
                if getattr(self, '_credential_issue_seq', 0) != issue_seq:
                    worker_ids = {}
                    credential_ids = self._roster_credential_ids(agents, worker_ids=worker_ids)
                if self._page_worker_credential_ids is None:
                    self._page_worker_credential_ids = worker_ids
                elif agents:
                    # Refresh in place so concurrent pages retain the same live index.
                    self._page_worker_credential_ids.clear()
                    self._page_worker_credential_ids.update(worker_ids)
            if grouped is not None:
                grouped['credential_ids'] = credential_ids
                grouped['revision'] = self.store.revision
            liveness_by_agent = {}
            if unconfirmed:
                filtered = []
                for a in agents:
                    liv = None
                    if 'scopes' not in a:
                        liv = self._agent_credential_liveness(
                            a, moment, raw_now, rows=self._roster_credentials(a, credential_ids[a['id']]))
                        liveness_by_agent[a['id']] = liv
                    with self._liveness_scope(a['id'], moment, liv):
                        if self.agent_scopes(a, moment=moment)[1] != 'set':
                            filtered.append(a)
                agents = filtered
            agents.sort(key=lambda a: a['id'])
            page = agents[offset:offset + limit]
            items = self._roster_views(page, principal, credential_ids, moment,
                                       wake_snapshots=wake_snapshots, raw_moment=raw_now,
                                       liveness_by_agent=liveness_by_agent)
            page_ids = {agent['id']: credential_ids[agent['id']] for agent in page}
            return items, len(agents), multiple_owners, page_ids, self._page_worker_credential_ids

    def get_agent(self, principal, agent_id, moment=None, *, wake_snapshots=None):
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            raw_now = self._raw_now()
            self._refresh_authority(principal, moment=moment)
            agent = self._agent_owned(principal, agent_id)
            return self.agent_view(agent, principal, moment=moment, wake_snapshots=wake_snapshots, raw_moment=raw_now)

    def agent_for_credential(self, principal, moment=None):
        """The agent behind an agent credential, for ``GET /v1/agents/me``."""
        with self.store.lock:
            moment = self._expiry_now() if moment is None else moment
            raw_now = self._raw_now()
            return self.agent_view(
                self._credential_agent(principal, moment=moment),
                principal, moment=moment, raw_moment=raw_now)

    def _credential_agent(self, principal, moment=None):
        """The shared live validator; caller holds the authority lock."""
        if principal is None or principal.via != 'credential' or not principal.agent_id:
            raise forbidden('An agent credential is required')
        self._refresh_authority(principal, moment=moment)
        return self._agent(principal.agent_id)

    def agent_wait_authority(self, principal):
        """Read the small wait identity and scope from one live authority view.

        kittrial-5bb.207 addendum 2 (section 1, P0/P1): the pass's expiry moment is read BEFORE ``store.lock`` (a SQLite
        commit when the clock moved, never under the lock), and serves the entry check. Inside the one lock hold there
        are reads only. The decisions and the exit still CALL _expiry_now, as the ordinary predicates do (addendum
        f82490bb); with the pass clock open they reuse that reading."""
        moment = self._expiry_now()
        with self.store.lock:
            return self._wait_scope_locked(principal, moment)

    def _wait_scope_locked(self, principal, moment, *, fixed=False):
        """The wait identity and scope; ``store.lock`` held. ``fixed`` (the activity fold's re-derivation of a binding)
        decides every step at ``moment`` and so reads no clock at all."""
        agent = self._credential_agent(principal, moment=moment)
        identity = {'id': agent['id'], 'actor': self.agent_actor(agent),
                    'projects': list(agent.get('projects') or []),
                    'role': agent.get('role')}
        projects = []
        notes = []
        for project in sorted(set(identity['projects'])):
            rights = []
            record = (self.state.get('projects') or {}).get(project)
            if isinstance(record, dict) and record.get('archived'):
                # kittrial-5bb.207 (the PM's ruling): an ARCHIVED project contributes no wait authority, fail closed.
                projects.append((project, ()))
                continue
            for capability in (CAP_READ, CAP_COORDINATE):
                try:
                    _project, role = self._decide_authority_locked(principal, project, capability,
                                                                   moment=moment if fixed else None)
                except HttpError as error:
                    if error.status not in (403, 404):
                        raise
                else:
                    rights.append((capability, role))
            projects.append((project, tuple(rights)))
            # kittrial-5bb.207 (v5 MUST-2): note eligibility, as note_projects decides it: the coordinate capability AND
            # the account's OWN owner or coordinator role (a superuser who is only a viewer coordinates nothing here).
            role = ((self.state.get('memberships') or {}).get(project) or {}).get(principal.user_id)
            if any(capability == CAP_COORDINATE for capability, _role in rights) and role in ('owner', 'coordinator'):
                notes.append(project)
        # Time can advance while deciding rights even though authority writes
        # cannot interleave. Refuse if the credential expired during this phase.
        self._refresh_authority(principal, moment=moment if fixed else None)
        scope = (identity['id'], identity['actor'], tuple(projects),
                 tuple(principal.scopes), principal.credential_project, tuple(notes[:NOTE_PROJECTS_MAX]))
        return identity, scope

    @staticmethod
    def wait_binding(scope, form):
        """What a wait reply of ``form`` is bound to (addendum 2 v5/v6): the identity, the projects THAT form used (a
        worker the readable ones, its empty reads included; a coordinator the coordinable ones), the credential's
        scopes and project, and the note set N. Two replies of different forms keep separate candidates."""
        capability = CAP_COORDINATE if form == 'coordinator' else CAP_READ
        used = tuple(project for project, rights in scope[2]
                     if any(held == capability for held, _role in rights))
        if form == 'worker':
            # r2 (R6/F1): a worker reply's plan-answer rows depend on the pass's coordinate set too.
            coordinable = tuple(project for project, rights in scope[2]
                                if any(held == CAP_COORDINATE for held, _role in rights))
            return (form, scope[0], scope[1], used, coordinable, scope[3], scope[4], scope[5])
        return (form, scope[0], scope[1], used, scope[3], scope[4], scope[5])

    def _wait_binding_holds(self, entry, moment):
        """Whether an accepted wait observation's binding still holds now (addendum 2 v3 section 3, MUST-2): True, False
        (the authority changed: the entry is obsolete), or None (a transient refusal, such as a busy store: kept).
        Caller holds store.lock; reads no clock."""
        stamp = entry.stamp
        principal = Principal(stamp.user_id, '', False, 'credential', '', credential_id=stamp.key,
                              agent_id=stamp.agent_id)
        try:
            scope = self._wait_scope_locked(principal, moment, fixed=True)[1]
            return self.wait_binding(scope, entry.binding[0]) == entry.binding
        except HttpError as error:
            return False if error.status in (401, 403, 404) else None

    def update_agent(self, principal, agent_id, payload, request_id=None):
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to change an agent')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent_owned(principal, agent_id)
            if agent.get('interviews') is True and 'projects' in payload:
                raise conflict(self.INTERVIEWER_NO_PROJECTS)          # kittrial-5bb.674 (I6): nothing widens it
            # The limit is judged with the other fields, before any of them is applied.
            if 'claim_limit' in payload:
                validate_claim_limit(payload.get('claim_limit'))
            if 'role' in payload:
                validate_agent_role(payload.get('role'))
            # Validate every field first and apply nothing until all of them pass, so a
            # refused change (an ungranted project, an over-long field, a clashing name)
            # leaves the live record exactly as it was. A rename in particular must not
            # stick on its own: it also renames the owner's secret file.
            changes = {}
            if 'name' in payload and payload.get('name') is not None:
                new_name = self._agent_name(payload.get('name'))
                self._check_agent_file_name(agent['owner'], new_name, exclude_id=agent['id'])
                changes['name'] = new_name
            for field, limit in (('tool', AGENT_TOOL_MAX), ('model', AGENT_MODEL_MAX),
                                 ('machine', AGENT_MACHINE_MAX), ('notes', AGENT_NOTES_MAX)):
                if field in payload:
                    changes[field] = self._agent_text(payload.get(field), field, limit)
            if 'working_directory' in payload:
                changes['working_directory'] = self._agent_working_directory(
                    payload.get('working_directory'), allow_empty=True)
            if 'projects' in payload:
                changes['projects'] = self._agent_projects(
                    principal, payload.get('projects'), owner_id=agent['owner'])
            if 'enabled' in payload and payload.get('enabled') is not None:
                changes['enabled'] = bool(payload.get('enabled'))
            if 'claim_limit' in payload:
                # Validated above; ``None`` clears it back to the default, which is what
                # an owner who empties the field on My agents sends.
                changes['claim_limit'] = validate_claim_limit(payload.get('claim_limit'))
            left = [pid for pid in (agent.get('projects') or []) if pid not in changes.get('projects', agent.get('projects') or [])]
            added = [pid for pid in changes.get('projects', []) if pid not in (agent.get('projects') or [])]
            # What this change WIDENS is taken back if it cannot be saved; what it narrows keeps its
            # effect (kittrial-5bb.487): projects added, a re-enable, a higher claim limit.
            was_enabled = bool(agent.get('enabled'))
            enabling = changes.get('enabled') is True and not was_enabled
            raising = ('claim_limit' in changes and
                       claim_limit.default_limit(dict(agent, claim_limit=changes['claim_limit']))
                       > claim_limit.default_limit(agent))
            # The trim waits from BEFORE the audit's length is taken: at the cap the grant events
            # appended below would otherwise push older events out, sit below ``audit_start`` and
            # survive the undo of the grants they describe (review of kittrial-5bb.487 F1).
            self._audit_defer_trim += 1
            try:
                unsaved_before = self.store.unsaved_since
                agent_before = copy.deepcopy(agent)
                audit_start = len(self.state['audit'])
                model_change = changes.pop('model', None) if 'model' in changes else None
                has_model_change = 'model' in payload
                agent.update(changes)
                if has_model_change:
                    self._apply_agent_model(agent, model_change, now_iso(self._now()), tool=agent.get('tool'))
                elif 'tool' in changes and agent.get('model') is not None:
                    self._apply_agent_model(agent, agent.get('model'), now_iso(self._now()), tool=agent.get('tool'))
                self._audit_project_grants(principal, agent, added, request_id)
                if 'role' in payload:
                    clean_role = validate_agent_role(payload.get('role'))
                    if clean_role is None:
                        agent.pop('role', None)
                    else:
                        agent['role'] = clean_role
                # An agent that leaves a project by THIS route leaves its coordinators too (review of
                # kittrial-5bb.209): the grant stayed in the state, unseen by the project's owner, and
                # took effect again when the project was put back, with no owner's decision.
                self._end_coordinator_grants(agent, left, principal, request_id,
                                             'the agent\'s projects were changed (PATCH /v1/agents)')
                if changes.get('enabled') is False:
                    if agent_before.get('enabled') is not False or not agent.get('disabled_at'):
                        agent['disabled_at'] = now_iso(self._now())
                    self._revoke_agent_credentials(agent)
                elif enabling:
                    agent.pop('disabled_at', None)
                if not (added or enabling or raising):
                    self._save_narrowing()
                    return self.agent_view(agent, principal)
                try:
                    self.store.save()
                except Exception as error:
                    agent['projects'] = [pid for pid in (agent.get('projects') or []) if pid not in added]
                    if enabling:
                        if 'enabled' in agent_before:
                            agent['enabled'] = agent_before['enabled']
                        else:
                            agent.pop('enabled', None)
                        if 'disabled_at' in agent_before:
                            agent['disabled_at'] = agent_before['disabled_at']
                        else:
                            agent.pop('disabled_at', None)
                    if raising:
                        if 'claim_limit' in agent_before:
                            agent['claim_limit'] = agent_before['claim_limit']
                        else:
                            agent.pop('claim_limit', None)
                    audit = self.state['audit']
                    grants = [event for event in audit[audit_start:] if event.get('action') == 'agents.project.granted'
                              and event.get('agent_id') == agent['id'] and event.get('project_id') in added]
                    for event in grants:
                        audit.remove(event)
                    if agent != agent_before or len(audit) != audit_start:
                        # Something else of this change holds (a removal, a disable, a lower limit, a
                        # role or folder): kept in memory, marked unsaved and audited as such.
                        try:
                            error.kept_narrowing = True
                        except AttributeError:
                            pass
                        if self.store.unsaved_since is None:
                            self.store.unsaved_since = self.store.clock()
                    elif len(audit) == audit_start:
                        # Nothing of this change is left in memory: a lock wait's unsaved mark goes too (F5).
                        self.store.unsaved_since = unsaved_before
                    raise
            finally:
                self._audit_defer_trim -= 1
                if not self._audit_defer_trim and len(self.state['audit']) > AUDIT_LIMIT:
                    del self.state['audit'][:len(self.state['audit']) - AUDIT_LIMIT]
            return self.agent_view(agent, principal)

    def lower_own_claim_limit(self, principal, value):
        """An agent credential lowers the claim limit on its OWN record (kittrial-5bb.302)."""
        return self.update_own_agent(principal, {'claim_limit': value})

    def update_own_agent(self, principal, payload):
        """An agent credential updates allowed fields on its OWN record (kittrial-5bb.302, .329).

        ``claim_limit`` may only be lowered (a whole number from 1 up to the CURRENT
        effective limit; raising stays the owner's or a superuser's move, refused with a
        sentence naming both and the My agents page). ``working_directory`` records the
        folder the agent runs in, validated with :meth:`_agent_working_directory` as a
        bounded Windows or POSIX folder path (1 to :data:`AGENT_DIRECTORY_MAX` characters,
        no control/bidi characters or prose). ``role`` records whether the
        agent runs as ``'worker'`` or ``'reviewer'``. Every requested field is validated
        before any is applied, so a refused field leaves the record untouched. The identity
        is the credential's own agent; no target id is taken, so this cannot reach another
        agent's record.
        """
        if principal is None or principal.via != 'credential' or not principal.agent_id:
            raise forbidden('An agent credential is required to change its own record')
        has_limit = 'claim_limit' in payload
        has_dir = 'working_directory' in payload
        has_role = 'role' in payload
        has_model = 'model' in payload
        new_dir = None
        if has_dir:
            new_dir = self._agent_working_directory(payload.get('working_directory'),
                                                    allow_empty=False)
        new_role = None
        if has_role:
            new_role = validate_agent_role(payload.get('role'))
        new_model = None
        if has_model:
            new_model = self._agent_text(payload.get('model'), 'model', AGENT_MODEL_MAX)
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent(principal.agent_id)
            current = claim_limit.default_limit(agent)
            wanted = None
            if has_limit:
                value = payload.get('claim_limit')
                try:
                    wanted = claim_limit.validate_limit(value)
                except ValueError as error:
                    raise invalid(str(error)) from None
                if wanted is None:
                    # The owner's route clears a value back to the default; on the agent's own
                    # route the body must be the number it will hold, never an absence. Name the
                    # field's own range (1..50), not the current value: a null is a malformed
                    # value, and the older sentence read "1 to <current>" (kittrial-5bb.303).
                    raise invalid('claim_limit: expected a whole number from %d to %d; an agent '
                                  'may only lower its own limit, so it must also be at most the '
                                  'current %d' % (claim_limit.LIMIT_MIN, claim_limit.LIMIT_MAX,
                                                  current))
                if wanted > current:
                    raise forbidden(claim_limit.raise_refusal(current, wanted),
                                    {'claim_limit': current, 'requested': wanted,
                                     'raise_by': claim_limit.RAISE_BY})
            old_dir = agent.get('working_directory')
            old_role = agent.get('role')
            old_model = agent.get('model')
            if has_limit:
                agent['claim_limit'] = wanted
            if has_dir:
                agent['working_directory'] = new_dir
            if has_role:
                if new_role is None:
                    agent.pop('role', None)
                else:
                    agent['role'] = new_role
            if has_model:
                self._apply_agent_model(agent, new_model, now_iso(self._now()), tool=agent.get('tool'))
            self.store.save()
            changed_count = sum(1 for flag in (has_limit, has_dir, has_role, has_model) if flag)
            if changed_count == 1:
                operation = ('agents.claim_limit.lower' if has_limit
                             else 'agents.working_directory.set' if has_dir
                             else 'agents.role.set' if has_role
                             else 'agents.model.set')
            else:
                operation = 'agents.me.update'
            result = {'operation': operation,
                      'agent': self.agent_view(agent, principal)}
            if has_limit:
                result.update({'old_limit': current, 'new_limit': wanted,
                               'raise_by': claim_limit.RAISE_BY})
            if has_dir:
                result.update({'old_working_directory': old_dir,
                               'new_working_directory': new_dir})
            if has_role:
                result.update({'old_role': old_role, 'new_role': new_role})
            if has_model:
                result.update({'old_model': old_model, 'new_model': agent.get('model')})
            return result

    def disable_agent(self, principal, agent_id):
        """Disable an agent and revoke every credential it holds, immediately."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to disable an agent')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent_owned(principal, agent_id)
            if agent.get('enabled') is not False or not agent.get('disabled_at'):
                agent['disabled_at'] = now_iso(self._now())
            agent['enabled'] = False
            self._revoke_agent_credentials(agent)
            self._save_narrowing()
            return self.agent_view(agent, principal)

    def enable_agent(self, principal, agent_id):
        """Re-enable an agent. Previously revoked credentials stay revoked."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to enable an agent')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent_owned(principal, agent_id)
            with self._widening() as change:
                change.remember(agent, 'enabled')
                change.remember(agent, 'disabled_at')
                agent['enabled'] = True
                agent.pop('disabled_at', None)
                change.save()
            return self.agent_view(agent, principal)

    def issue_agent_credential(self, principal, agent_id, *, scopes=None, label=None,
                               request_id=None):
        """Mutate under the HTTP boundary, which owns saving and rollback."""
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to issue an agent credential')
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent_owned(principal, agent_id)
            if not agent.get('enabled'):
                raise conflict('A disabled agent cannot receive a credential')
            before = self.agent_scopes(agent)
            credential, secret = self._issue_agent_credential_locked(
                principal, agent, scopes=scopes, label=label)
            self._audit_agent_credential(principal, agent, credential, 'agents.credentials.issued',
                                         before, request_id)
            return {
                'operation': 'agents.credentials.issue',
                'agent': agent['id'],
                'credential': dict(self.credential_view(credential), secret=secret,
                                   secret_available=True),
                'setup': self.agent_setup(agent, secret),
                'secret_available': True,
            }

    def agent_extension_target(self, principal, agent_id, credential_id, project_id=None):
        """Recheck live authority and exact target even for an already completed retry.

        Caller holds store.lock through this check, mutation, state save and receipt.
        A project's owner only reaches agents still granted there. Coordinator roles,
        grants and both credential kinds never confer this human authority.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to extend an agent credential')
        with self.store.lock:
            self.check_authority(principal, project_id,
                                 CAP_AGENTS if project_id is None else CAP_PROJECT_ADMIN)
            agent = self._agent_owned(principal, agent_id) if project_id is None else self._agent(agent_id)
            if agent.get('interviews') is True:
                raise conflict(self.INTERVIEWER_NO_EXTENSION)         # kittrial-5bb.674 (I6)
            if project_id is not None:
                if project_id not in (agent.get('projects') or []):
                    raise not_found('Agent not found')
                # The owner's live account must still be entitled to this grant.
                self._agent_projects(principal, [project_id], owner_id=agent['owner'])
            owner = self.state['users'].get(agent['owner'])
            if not owner or owner.get('disabled'):
                raise conflict('A disabled or missing account cannot extend a credential')
            if not agent.get('enabled'):
                raise conflict('A disabled agent cannot extend a credential')
            credential = self.state['credentials'].get(credential_id)
            if not isinstance(credential, dict) or credential.get('agent_id') != agent['id'] or \
                    credential.get('user_id') != agent['owner'] or credential.get('project_id') is not None:
                raise not_found('Credential not found')
            if credential.get('suspended') and not credential.get('revoked'):
                raise conflict(CREDENTIAL_SUSPENDED_MESSAGE)
            if not self._credential_live(credential):
                raise conflict('An expired or revoked credential cannot be extended; issue a new secret')
            if is_fenced(credential):
                raise conflict(self.FENCED_NO_EXTENSION)              # kittrial-5bb.753
            if not has_ordinary_scopes(credential):
                raise conflict(self.UNUSABLE_SCOPES_NO_EXTENSION)     # kittrial-5bb.753 r3
            return agent, credential

    def extend_agent_credential(self, principal, agent_id, credential_id, *, project_id=None,
                                request_id=None):
        """Extend this same key to max(old expiry, now + configured life), never revive.

        No secret is made or returned; identity, hash, scopes, actor, issuer and grants
        remain unchanged. Existing route transaction owns persistence and rollback.

        The extension is a legitimate write, so it stamps ``agent_written_raw`` with this
        raw instant (kittrial-5bb.294 item 4). The read cap then measures from here, not
        from first issuance, and the new expiry is at most ``now + lifetime`` (lifetime is
        capped at 366 days), so a legitimately extended key is never cut by its own write.
        """
        with self.store.lock:
            agent, credential = self.agent_extension_target(principal, agent_id, credential_id, project_id)
            previous = credential['expires_at']
            updated = self.agent_credential_extension(credential, moment=self._expiry_now(), raw=self._raw_now())
            credential.update(updated)
            if 'issued_raw' not in updated:
                credential.pop('issued_raw', None)
            event = self.audit(request_id, principal, 'agents.credentials.extended', 'committed',
                               actor=self.agent_actor(agent), project_id=project_id)
            event.update(agent_id=agent_id, target_credential_id=credential_id,
                         expires_before=now_iso(previous), expires_after=now_iso(updated['expires_at']))
            return {'operation': 'agents.credentials.extend', 'agent': agent_id,
                    'credential': self.agent_credential_expiry_view(credential),
                    'secret_available': False}

    def agent_credential_extension(self, credential, *, moment, raw, days=None):
        """The deadline change shared by the human route and stopped-service operator command."""
        lifetime = None if days is None else validate_agent_credential_days(days) * 86400
        expiry = self._agent_expiry_metadata(moment, raw=raw, lifetime=lifetime)
        previous = credential['expires_at']
        expires = max(previous, expiry['expires_at'])
        old_raw = credential.get('agent_raw_expires_at')
        issued = credential.get('issued_raw')
        if old_raw is None:
            old_raw = float(issued) + self.credential_ttl if issued is not None else raw + previous - moment
        raw_expires = max(old_raw, expiry['agent_raw_expires_at'])
        self._validate_agent_expiry_stamps(expires, raw_expires)
        updated = dict(credential, expires_at=expires, agent_raw_expires_at=raw_expires, agent_written_raw=raw)
        if 'agent_issued_raw' not in updated and issued is not None:
            updated['agent_issued_raw'] = issued
        # A legacy record without either issuance stamp still has no known issuance instant.
        # Older kits use their stored deadline when the fixed raw-age cap would cut a new extension short.
        if issued is not None and raw_expires > float(issued) + self.credential_ttl:
            del updated['issued_raw']
        return updated

    def revoke_agent_credential(self, principal, agent_id, credential_id,
                                request_id=None, keep=None, compromised_at=None):
        """Revoke in memory; the HTTP boundary saves without resurrecting access.

        ``keep`` (kittrial-5bb.630 r2, codexrev M4): a superseded-key revoke names the newer key it keeps, and it is
        verified here, under the store lock, before anything changes: this agent's, not this key, not revoked, working
        now, of the same scope set, and newer. Otherwise 409 and nothing is revoked or audited. Without ``keep`` the
        revoke is unchanged.

        ``compromised_at`` (kittrial-5bb.669): the revoke states that the key was COMPROMISED, and when. It must
        read as an ISO-8601 moment that is not in the future, else 400 and nothing changes. The time is kept on the
        credential record (``compromised_at``, shown by :meth:`credential_view`, named on the revocation's audit
        event) and is what the scores fold lists voids by: the voids made with the key strictly after it are listed for
        review, and no score moves. It is stated ONCE: the same moment again is the retry of a revoke (nothing is
        audited twice), another moment is a conflict (409), and a key already revoked plain takes the statement on
        its record without a second revocation. The record of a compromised credential is never pruned
        (:meth:`_prune_agent_credentials`): the listing reads it.
        """
        if principal is None or principal.via == 'credential':
            raise forbidden('Session authority required to revoke an agent credential')
        stated = self._compromise_time(compromised_at)
        with self.store.lock:
            self._refresh_authority(principal)
            agent = self._agent_owned(principal, agent_id)
            credential = self.state['credentials'].get(credential_id)
            if not isinstance(credential, dict) or \
                    credential.get('agent_id') != agent['id']:
                raise not_found('Credential not found')
            # codexrev M2 (r2 review): a supplied keep is verified BEFORE the already-revoked no-op, so success on a
            # guarded revoke always means the kept key held at that moment.
            if keep is not None:
                self._require_kept_credential(agent, credential, keep)
            if credential.get('revoked'):
                # A retry after a failed save can persist the pending revocation,
                # without claiming another revocation or appending a second event. A compromise
                # stated on a key already revoked is kept on its record the same way, and is
                # audited once on its own: the statement is a fact the scores listing reads, so
                # who stated it and when is kept (the retry of a statement writes nothing).
                if self._state_compromise(credential, compromised_at, stated):
                    self._audit_compromise(request_id, principal, agent, credential)
                return {'id': credential_id, 'agent': agent['id'], 'revoked': True}
            before = self.agent_scopes(agent)
            credential['revoked'] = True
            credential['revoked_at'] = now_iso(self._now())
            self._record_agent_credential_end(agent, credential)
            self._state_compromise(credential, compromised_at, stated)
            self._prune_agent_credentials(agent)
            event = self._audit_agent_credential(principal, agent, credential, 'agents.credentials.revoked',
                                                 before, request_id)
            if stated is not None:
                event['compromised_at'] = credential['compromised_at']
        return {'id': credential_id, 'agent': agent['id'], 'revoked': True}

    def _compromise_time(self, value):
        """The moment a revoke states a key was compromised at: ``None`` when it states none, an aware UTC
        ``datetime`` that is not in the future, else 400 (kittrial-5bb.669)."""
        if value is None:
            return None
        parsed = lanes.moment(value.strip()) if isinstance(value, str) else None
        if parsed is None:
            raise invalid('compromised_at must be an ISO-8601 moment')
        if parsed.timestamp() > self._expiry_now():
            raise invalid('compromised_at must not be in the future')
        return parsed

    def _state_compromise(self, credential, value, stated):
        """Keep the stated compromise time on the credential record, once (kittrial-5bb.669).

        The same moment again is a retry; another moment is a conflict and the first one stands.
        The text is kept as it was stated, so the record quotes the statement. Answered: whether
        the statement was written now (a retry and no statement answer ``False``).
        """
        if stated is None:
            return False
        held = lanes.moment(credential.get('compromised_at'))
        if held is not None:
            if held == stated:
                return False
            raise conflict('The credential already states a compromise time; another time is a conflict',
                           {'compromised_at': credential['compromised_at']})
        credential['compromised_at'] = value.strip()
        return True

    def _audit_compromise(self, request_id, principal, agent, credential):
        """One ``agents.credentials.compromised`` event: a key already revoked is stated compromised
        (kittrial-5bb.669). A revoke that states it carries the time on its own event instead."""
        event = self.audit(request_id, principal, 'agents.credentials.compromised', 'committed',
                           actor=self.agent_actor(agent))
        event.update(agent_id=agent['id'], target_credential_id=credential['id'],
                     compromised_at=credential['compromised_at'])
        return event

    def _require_kept_credential(self, agent, credential, keep):
        """Refuse (409) unless ``keep`` names a newer working key of the same scopes on the same agent."""
        kept = self.state['credentials'].get(keep) if isinstance(keep, str) else None
        ok = (isinstance(kept, dict) and keep != credential.get('id') and kept.get('agent_id') == agent['id']
              and not kept.get('revoked') and self._credential_live(kept, self._expiry_now())
              and sorted(kept.get('scopes') or []) == sorted(credential.get('scopes') or [])
              and isinstance(kept.get('created_at'), str) and isinstance(credential.get('created_at'), str)
              and kept['created_at'] > credential['created_at'])
        if not ok:
            raise conflict('The key to keep is no longer a newer working key of the same scopes; nothing was revoked')

    # -- idempotency -----------------------------------------------------------
    def _idempotency_key(self, principal, project_id, route, key):
        # Bind the namespace to the *full semantic target* (principal, credential,
        # project, route target and key). ``route`` is supplied as
        # "<operation> <method> <path>" so two different account/member/task targets
        # can never share a receipt even when the payload and key are identical.
        scope = '%s|%s|%s|%s|%s' % (principal.user_id, principal.credential_id or '-',
                                    project_id or '-', route, key)
        return hashlib.sha256(scope.encode('utf-8')).hexdigest()

    def idempotency_check(self, principal, project_id, route, key, body_hash):
        """Return 'replay' result, 'unknown', or None to proceed. Raises on conflict."""
        if key is None:
            return None
        digest = self._idempotency_key(principal, project_id, route, key)
        with self.store.lock:
            record = self.store.records.get('idempotency', digest)
            if record is None:
                return None
            if record['request_hash'] != body_hash:
                raise conflict('Idempotency key reused with a different request payload')
            if record['state'] == 'committed':
                return ('replay', record['status'], record['response'])
            if record['state'] == 'unknown':
                return ('unknown', None, None)
            raise conflict('An identical request is already in progress')
        return None

    def idempotency_reserve(self, principal, project_id, route, key, body_hash, *,
                            canonical=False):
        """Atomically check and reserve one idempotency key in a single lock hold.

        Returns ``('replay', status, response)`` for a committed exact retry,
        ``('reconcile', digest, None)`` when a prior attempt reserved the identity but
        did not record a result (only the canonical path can reconcile) and
        ``('new', digest, None)`` when this caller now owns the key. A second
        concurrent identical request can therefore never overwrite the reservation:
        it sees ``in_progress`` and either reconciles (canonical) or gets a 409.

        The record lives in the SQLite record store, not in the JSON state document, so
        a keyed operation no longer rewrites that document and its retention is by time
        only (``purge`` deletes past ``expires_at``; there is no count/byte eviction).
        """
        if key is None:
            return ('new', None, None)
        digest = self._idempotency_key(principal, project_id, route, key)
        with self.store.lock:
            record = self.store.records.get('idempotency', digest)
            if record is not None:
                if record['request_hash'] != body_hash:
                    raise conflict('Idempotency key reused with a different request payload')
                if record['state'] == 'committed':
                    return ('replay', record['status'], record['response'])
                if record['state'] == 'unknown' or record.get('canonical'):
                    return ('reconcile', digest, None)
                raise conflict('An identical request is already in progress')
            self.store.records.put('idempotency', digest, {
                'principal': principal.user_id, 'project_id': project_id, 'route': route,
                'request_hash': body_hash, 'state': 'in_progress', 'status': None,
                'response': None, 'canonical': bool(canonical),
                'created_at': now_iso(self._now()),
                'expires_at': self._now() + self.idempotency_ttl,
            })
        return ('new', digest, None)

    def idempotency_begin(self, principal, project_id, route, key, body_hash):
        if key is None:
            return None
        digest = self._idempotency_key(principal, project_id, route, key)
        with self.store.lock:
            self.store.records.put('idempotency', digest, {
                'principal': principal.user_id, 'project_id': project_id, 'route': route,
                'request_hash': body_hash, 'state': 'in_progress', 'status': None,
                'response': None, 'created_at': now_iso(self._now()),
                'expires_at': self._now() + self.idempotency_ttl,
            })
        return digest

    def idempotency_commit(self, digest, status, response, written_at=None):
        """Keep the answer of a committed write for a retry; ``written_at`` is the server's time of the write.

        The time is kept beside the answer and not only in it, because an answer that is a
        JSON list or empty has no field for it and its retry must carry the same header
        (kittrial-5bb.97).
        """
        if digest is None:
            return
        with self.store.lock:
            record = self.store.records.get('idempotency', digest)
            if record is not None:
                record.update(state='committed', status=status, response=response)
                if written_at is not None:
                    record['written_at'] = written_at
                self.store.records.put('idempotency', digest, record)

    def idempotency_written_at(self, principal, project_id, route, key):
        """The server's time kept with the committed answer of this request, or None.

        An answer stored before the time was kept beside it has it only in its body, when
        that is an object with ``server_time``.
        """
        if key is None:
            return None
        digest = self._idempotency_key(principal, project_id, route, key)
        with self.store.lock:
            record = self.store.records.get('idempotency', digest)
        if not isinstance(record, dict) or record.get('state') != 'committed':
            return None
        kept = record.get('written_at')
        if isinstance(kept, str):
            return kept
        body = record.get('response')
        inside = body.get('server_time') if isinstance(body, dict) else None
        return inside if isinstance(inside, str) else None

    def idempotency_unknown(self, digest):
        if digest is None:
            return
        with self.store.lock:
            record = self.store.records.get('idempotency', digest)
            if record is not None:
                record['state'] = 'unknown'
                self.store.records.put('idempotency', digest, record)

    def idempotency_release(self, digest):
        if digest is None:
            return
        with self.store.lock:
            self.store.records.delete('idempotency', digest)

    # -- canonical result replay (record store, time-only retention) -------------
    def result_get(self, key):
        """The committed canonical result for ``key``, or ``_RESULT_MISSING``."""
        record = self.store.records.get('result', key)
        if record is None:
            return _RESULT_MISSING
        return record.get('result')

    def has_result(self, key):
        """Whether the record store holds a result for ``key`` (a stored ``None`` counts)."""
        return self.store.records.get('result', key) is not None

    def result_put(self, key, value, written_at=None, binding=None):
        """Record one committed canonical result with time-only retention.

        ``written_at`` is the server's time of the write, kept with the result: a retry
        that is answered from this row (its idempotency row gone, or never committed) must
        carry the time of the write and not the time of the retry (kittrial-5bb.97).
        ``binding`` (kittrial-5bb.750) is the request a merge-slot acquire result answers,
        kept in the same row; the other routes pass none and their rows are unchanged.
        """
        record = {'result': value}
        if isinstance(written_at, str):
            record['written_at'] = written_at
        if binding is not None:
            record['binding'] = binding
        self.store.records.put('result', key, record, ttl=self.result_retention)

    def result_record(self, key):
        """The whole stored result row for ``key``, read ONCE, or ``_RESULT_MISSING``.

        kittrial-5bb.750 (r6 item 3): each accessor above does its own ``records.get``, and
        each samples the clock, so a row present at one read can expire before the next. A
        merge-slot acquire hit reads its result, time and binding from this one read.
        """
        record = self.store.records.get('result', key)
        return _RESULT_MISSING if record is None else record

    def result_written_at(self, key):
        """The server's time kept with the result for ``key``; None when there is no row or it kept none."""
        record = self.store.records.get('result', key)
        kept = record.get('written_at') if isinstance(record, dict) else None
        return kept if isinstance(kept, str) else None

    # -- HTTP-facing copies (never expose secrets) -----------------------------
    def export_state(self):
        """A backup-safe snapshot (no plaintext secret is ever stored anyway), in the document shape the Store
        writes (kittrial-5bb.607 r2, item 4): fenced credentials under their own keys, so an older kit that
        restores this export still cannot find them."""
        with self.store.lock:
            document, _fenced = split_fenced(self.state)
            return json.loads(json.dumps(document))
