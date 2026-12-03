"""Episode-keyed, transparent wait snoozes (kittrial-5bb.598 Slice 2, §2.3, SHOULD-1/5).

A snooze is a reserved native comment ``Kind: wait-snooze-v1\\n{canonical_json}`` paired with
a host journal entry in ``<project>/.wait-snoozes/<sha256>.json`` written under the exclusive
project lock. Plain reads are strictly read-only and honour only journal-backed snoozes.

Core guarantees:
- **Never hides a row:** Snoozes remain visible on every list, board, and count, and expire
  automatically once ``now >= until``. The latest accepted snooze is authoritative (shortening
  an earlier longer ``until`` never resurrects the old expiry).
- **Always bounded (422):** Requires ``reason`` (1..300 single-line printable chars) and a
  strictly future ``until`` ISO-8601 timestamp with seconds and timezone offset, at most
  ``SNOOZE_MAX_AHEAD_DAYS`` (7 days) ahead. Missing ``until`` is refused (422).
- **Anti-self-suppression (SHOULD-1):** A snooze issued by a member/party of ``waiting_on``,
  by the waiting lane itself, or by the owner of a silent lane sets ``waited_on_party=True``
  and ``suppresses_owner_notice=False``, so the +4 h owner escalation still fires with the
  snoozer, reason, and ``until``.
- **Renewal cap (409):** At most ``MAX_SNOOZES_PER_EPISODE`` (2) snoozes per ``episode_id``
  (and total span <= 7 days from the first snooze); a 3rd snooze is refused (409) unless
  issued by a human project owner who is NOT the waited-on party. Every accepted operation
  carries a unique ``snooze_id`` and monotonic ``seq``; ``request_id`` enables idempotent
  replay and partial-write reconciliation.
- **Wake isolation (SHOULD-5):** ``Kind: wait-snooze-v1`` comments are excluded from
  ``briefing.wait_activity_marker`` and ``waiting.comment_pointers`` so snoozing never wakes
  a waiting lane.
"""
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
import re
import stat
import uuid

import lane_state
import record_json
from requirements import canonical_bytes, content_hash
from reserved_comments import WAIT_SNOOZE_PREFIX as PREFIX

KIND = 'wait-snooze-v1'
JOURNAL_KIND = 'wait-snooze'
JOURNAL_DIR = '.wait-snoozes'
REASON_LIMIT = 300
SNOOZE_MAX_AHEAD_DAYS = 7
MAX_SNOOZES_PER_EPISODE = 2
JOURNAL_FILE_LIMIT = 65536
MAX_JOURNAL_FILES = 10000

REQUEST_FIELDS = frozenset({'schema_version', 'task', 'episode_id', 'reason', 'until', 'request_id'})
REQUIRED_REQUEST_FIELDS = frozenset({'task', 'episode_id', 'reason', 'until'})
PAYLOAD_FIELDS = frozenset({
    'schema_version', 'task', 'episode_id', 'reason', 'until',
    'actor', 'actor_display', 'waited_on_party', 'suppresses_owner_notice', 'created_at',
    'snooze_id', 'seq', 'request_id',
})
JOURNAL_FIELDS = frozenset({
    'schema_version', 'kind', 'task', 'episode_id', 'comment_id',
    'actor', 'payload', 'sha256', 'created_at',
})

IDENTITY_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}\Z')
EPISODE_RE = re.compile(r'[A-Za-z0-9_-]{8,64}\Z')
ACTOR_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@:/-]{0,127}\Z')
REQUEST_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z')

_POSIX_DIR_FD = (
    os.name != 'nt'
    and hasattr(os, 'O_NOFOLLOW')
    and hasattr(os, 'O_DIRECTORY')
    and os.open in getattr(os, 'supports_dir_fd', set())
)


class SnoozeRefusal(ValueError):
    """Structured refusal carrying an HTTP status code (422 validation, 409 conflict, 404/403)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)


class SnoozeUncertain(SnoozeRefusal):
    """Partial-write outcome after an audit comment was recorded (HTTP 503, never 'Nothing was written')."""

    def __init__(self, message, *, comment_id=None):
        super().__init__(503, message)
        self.comment_id = str(comment_id) if comment_id is not None else None


def _iso_utc(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _refuse(status, message):
    return SnoozeRefusal(status, message.rstrip() + ' Nothing was written.')


def _validate_reason(value):
    if not isinstance(value, str) or not value.strip():
        raise _refuse(422, 'A snooze reason must be nonempty single-line text.')
    if len(value) > REASON_LIMIT:
        raise _refuse(422, 'A snooze reason is limited to %d characters.' % REASON_LIMIT)
    if '\n' in value or '\r' in value or not value.isprintable():
        raise _refuse(422, 'A snooze reason must be one line without control or direction characters.')
    return value.strip()


def _validate_until(value, now):
    if value is None or (isinstance(value, str) and not value.strip()):
        raise _refuse(422, "A snooze requires an explicit future 'until' timestamp (ISO-8601 with seconds and offset).")
    if not isinstance(value, str) or not lane_state.NOT_BEFORE_SHAPE.fullmatch(value.strip()):
        raise _refuse(422, "Invalid 'until' timestamp: expected full ISO-8601 with seconds and timezone offset.")
    raw = value.strip()
    try:
        dt = lane_state.parse_moment(raw, 'until')
    except ValueError as exc:
        raise _refuse(422, str(exc)) from None
    now_utc = now.astimezone(timezone.utc)
    if dt <= now_utc:
        raise _refuse(422, "A snooze 'until' timestamp must be strictly in the future.")
    if (dt - now_utc) > timedelta(days=SNOOZE_MAX_AHEAD_DAYS):
        raise _refuse(422, "A snooze 'until' timestamp may be at most %d days ahead." % SNOOZE_MAX_AHEAD_DAYS)
    return _iso_utc(dt), dt


def _validate_request_id(value):
    if value is None:
        return None
    if not isinstance(value, str) or not REQUEST_ID_RE.fullmatch(value):
        raise _refuse(422, 'Invalid request_id: expected 1..128 ASCII identifier characters.')
    return value


def validate_request(body, *, now=None):
    """Validate a caller snooze request before any write. Raises SnoozeRefusal(422) on error."""
    if not isinstance(body, dict):
        raise _refuse(422, 'Snooze request must be a JSON object.')
    unknown = sorted(set(body) - REQUEST_FIELDS)
    if unknown:
        raise _refuse(422, 'Snooze request carries unknown field(s): %s.'
                      % ', '.join(str(k) for k in unknown[:5]))
    if 'schema_version' in body:
        sv = body['schema_version']
        if type(sv) is not int or sv != 1:
            raise _refuse(422, 'Snooze request schema_version must be 1.')
    task = body.get('task')
    if not isinstance(task, str) or not IDENTITY_RE.fullmatch(task):
        raise _refuse(422, 'Snooze request requires a valid task id.')
    episode_id = body.get('episode_id')
    if not isinstance(episode_id, str) or not EPISODE_RE.fullmatch(episode_id):
        raise _refuse(422, 'Snooze request requires a valid episode_id.')
    reason = _validate_reason(body.get('reason'))
    request_id = _validate_request_id(body.get('request_id'))
    if now is None:
        now = datetime.now(timezone.utc)
    until_iso, until_dt = _validate_until(body.get('until'), now)
    out = {
        'task': task,
        'episode_id': episode_id,
        'reason': reason,
        'until': until_iso,
        'until_dt': until_dt,
    }
    if request_id is not None:
        out['request_id'] = request_id
    return out


def comment_body(payload):
    """Exact native comment body for a validated snooze payload."""
    return PREFIX + canonical_bytes(payload).decode('utf-8')


def parse_text(text):
    """Parse a ``Kind: wait-snooze-v1`` comment payload, or raise ValueError."""
    if not isinstance(text, str) or not text.startswith(PREFIX):
        raise ValueError('not a wait snooze record')
    raw = text[len(PREFIX):]
    try:
        data = record_json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError('not canonical JSON') from None
    if not isinstance(data, dict) or canonical_bytes(data).decode('utf-8') != raw:
        raise ValueError('not canonical JSON')
    return data


def parse_comment_add_id(stdout):
    """Extract the created comment id from ``bd comments add --json`` stdout via ``record_json.loads``."""
    try:
        parsed = record_json.loads(stdout)
    except (ValueError, TypeError):
        return None
    if isinstance(parsed, dict) and parsed.get('id') is not None:
        return str(parsed['id'])
    return None


def _owns_lane(candidate, lane_actor, *, resolver=None, authority_state=None):
    """Single lane-ownership predicate shared with ``waits._AuthorityResolver.caller_owns_lane``."""
    if not candidate or not lane_actor:
        return False
    if resolver is not None and hasattr(resolver, 'caller_owns_lane'):
        if resolver.caller_owns_lane(candidate, lane_actor):
            return True
    if isinstance(authority_state, dict):
        agents = authority_state.get('agents') or {}
        base = str(lane_actor).split('/', 1)[0]
        agent = agents.get(base)
        if isinstance(agent, dict) and agent.get('owner') == candidate:
            return True
    return False


def _principal_matches(actor, caller_principal, other_actor, resolver):
    """True when caller (via ``actor`` or ``caller_principal``) shares a session principal with ``other_actor``."""
    if not other_actor or resolver is None:
        return False
    owners = getattr(resolver, 'owners', None)
    if not isinstance(owners, dict):
        return False
    other_principal = owners.get(other_actor)
    if isinstance(caller_principal, str) and caller_principal:
        if caller_principal == other_actor or (other_principal and caller_principal == other_principal):
            return True
    if isinstance(actor, str) and actor and other_principal:
        actor_principal = owners.get(actor)
        if actor_principal and actor_principal == other_principal:
            return True
    return False


def is_waited_on_party(actor, wait_record, *, resolver=None, caller_user_id=None,
                       caller_principal=None, authority_state=None, project=None):
    """True when ``actor`` belongs to the party being waited on (SHOULD-1 anti-self-suppression).

    - The waiting lane itself (``wait_record['actor']``) — including another registered session
      of the same bound ``caller_principal`` — is ALWAYS treated as a party for every wait kind
      (prevents a lane from suppressing owner escalation on its own wait).
    - For a silent lane (``waiting_on is None``): True when ``actor`` / ``caller_user_id`` /
      ``caller_principal`` is the silent lane itself OR owns the silent lane (same ownership
      relation as ``waits._AuthorityResolver.caller_owns_lane``).
    - For a role wait (``coordinator``, ``reviewer``, ``user``): True when ``actor`` (or
      ``caller_user_id`` / ``caller_principal``) holds that role in the project (and for ``user``,
      owns the lane).
    - For a named actor wait: True when ``actor`` / ``caller_user_id`` / ``caller_principal``
      matches ``waiting_on`` or shares the same owning principal/party.
    """
    from briefing import same_activity_actor
    target = wait_record.get('waiting_on') if isinstance(wait_record, dict) else None
    lane_actor = wait_record.get('actor') if isinstance(wait_record, dict) else None
    candidates = [c for c in (actor, caller_user_id, caller_principal) if isinstance(c, str) and c]
    if lane_actor and (
        any(same_activity_actor(c, lane_actor) for c in candidates)
        or _principal_matches(actor, caller_principal, lane_actor, resolver)
    ):
        return True
    if not target:
        if any(
            _owns_lane(c, lane_actor, resolver=resolver, authority_state=authority_state)
            for c in candidates
        ):
            return True
        if caller_principal and resolver is not None and lane_actor:
            from waits import resolve_ssh_lane_owner
            mapped, fell_back = resolve_ssh_lane_owner(
                lane_actor, getattr(resolver, 'owners', {}),
                getattr(resolver, 'lane_owners', {}), getattr(resolver, 'operators', ()),
            )
            if not fell_back and caller_principal in mapped:
                return True
        return False
    target_l = str(target).lower()
    if target_l in ('coordinator', 'reviewer', 'user'):
        if resolver is not None:
            for cand in candidates:
                if target_l in resolver.caller_roles(cand):
                    return True
        if target_l == 'user':
            if any(_owns_lane(c, lane_actor, resolver=resolver, authority_state=authority_state)
                   for c in candidates):
                return True
            if caller_principal and resolver is not None and lane_actor:
                from waits import resolve_ssh_lane_owner
                mapped, fell_back = resolve_ssh_lane_owner(
                    lane_actor, getattr(resolver, 'owners', {}),
                    getattr(resolver, 'lane_owners', {}), getattr(resolver, 'operators', ()),
                )
                if not fell_back and caller_principal in mapped:
                    return True
        if isinstance(authority_state, dict) and project:
            members = (authority_state.get('memberships') or {}).get(project) or {}
            for cand in candidates:
                role = members.get(cand)
                if target_l == 'coordinator' and role in ('coordinator', 'owner'):
                    return True
                if target_l == 'reviewer' and role in ('coordinator', 'owner'):
                    return True
        return False
    # Named actor target
    for cand in candidates:
        if same_activity_actor(cand, target):
            return True
    if _principal_matches(actor, caller_principal, target, resolver):
        return True
    if isinstance(authority_state, dict):
        agents = authority_state.get('agents') or {}
        target_agent = agents.get(str(target).split('/', 1)[0])
        target_owner = target_agent.get('owner') if isinstance(target_agent, dict) else None
        for cand in candidates:
            if target_owner and cand == target_owner:
                return True
            cand_agent = agents.get(str(cand).split('/', 1)[0])
            cand_owner = cand_agent.get('owner') if isinstance(cand_agent, dict) else None
            if cand_owner and (cand_owner == target or (target_owner and cand_owner == target_owner)):
                return True
    return False


def check_renewal_allowed(prior_entries, *, until_dt, now, waited_on_party,
                          is_human_project_owner=False):
    """Enforce MAX_SNOOZES_PER_EPISODE = 2 and 7-day total span (409 unless non-waited-on human owner)."""
    override = bool(is_human_project_owner and not waited_on_party)
    if len(prior_entries) >= MAX_SNOOZES_PER_EPISODE and not override:
        raise _refuse(
            409,
            'Snooze renewal limit reached (%d per episode); only a human project owner who is not '
            'the waited-on party may extend further.' % MAX_SNOOZES_PER_EPISODE,
        )
    if prior_entries and not override:
        first_times = []
        for item in prior_entries:
            ts = item.get('created_at')
            if isinstance(ts, str) and ts:
                try:
                    first_times.append(lane_state.parse_moment(ts, 'created_at'))
                except ValueError:
                    pass
        if first_times:
            earliest = min(first_times)
            if (until_dt - earliest) > timedelta(days=SNOOZE_MAX_AHEAD_DAYS):
                raise _refuse(
                    409,
                    'Snooze renewals on one episode cannot extend more than %d days from the first snooze.'
                    % SNOOZE_MAX_AHEAD_DAYS,
                )


def _valid_suppression_flags(payload):
    """True when ``waited_on_party`` / ``suppresses_owner_notice`` are exact, consistent bools."""
    if not isinstance(payload, dict):
        return False
    waited_on = payload.get('waited_on_party')
    suppresses = payload.get('suppresses_owner_notice')
    if type(waited_on) is not bool or type(suppresses) is not bool:
        return False
    if suppresses != (not waited_on):
        return False
    if 'owner_override' in payload:
        ov = payload['owner_override']
        if type(ov) is not bool or (ov and waited_on):
            return False
    return True


def _validate_journal_entry(data):
    if not isinstance(data, dict):
        return None
    if data.get('schema_version') != 1 or data.get('kind') != JOURNAL_KIND:
        return None
    payload = data.get('payload')
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get('episode_id'), str) or not EPISODE_RE.fullmatch(payload['episode_id']):
        return None
    if not isinstance(payload.get('task'), str) or not IDENTITY_RE.fullmatch(payload['task']):
        return None
    reason = payload.get('reason')
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_LIMIT
            or '\n' in reason or '\r' in reason or not reason.isprintable()):
        return None
    if not isinstance(payload.get('until'), str):
        return None
    try:
        until_dt = lane_state.parse_moment(payload['until'], 'until')
    except (ValueError, OverflowError):
        return None
    created = payload.get('created_at')
    if not isinstance(created, str) or not created.strip():
        return None
    try:
        created_dt = lane_state.parse_moment(created, 'created_at')
    except (ValueError, OverflowError):
        return None
    if (until_dt - created_dt) > timedelta(days=SNOOZE_MAX_AHEAD_DAYS):
        return None
    if not _valid_suppression_flags(payload):
        return None
    if data.get('sha256') != content_hash(payload):
        return None
    return payload


def _entry_sort_key(payload):
    seq = payload.get('seq')
    seq_int = seq if type(seq) is int else 0
    return (
        str(payload.get('created_at') or ''),
        seq_int,
        str(payload.get('snooze_id') or ''),
        str(payload.get('until') or ''),
    )


def _open_dir_nofollow(project, *, create=False):
    """Open ``<project>/.wait-snoozes`` with O_NOFOLLOW/O_DIRECTORY on POSIX, returning ``(dfd, path)``.

    Returns ``(None, path)`` on Windows where ``dir_fd``/``O_NOFOLLOW`` are unavailable,
    after symlink checks and (when ``create=True``) creating the directory.
    """
    proj_path = Path(project)
    jpath = proj_path / JOURNAL_DIR
    if not _POSIX_DIR_FD:
        if proj_path.is_symlink() or jpath.is_symlink():
            raise _refuse(422, 'Refusing %s: the path is a symlink.' % JOURNAL_DIR)
        if create:
            try:
                jpath.mkdir(mode=0o700, exist_ok=True)
            except OSError as exc:
                raise _refuse(422, 'Cannot create %s: %s.' % (JOURNAL_DIR, exc)) from None
        if not jpath.is_dir():
            if create:
                raise _refuse(422, '%s is not a directory.' % JOURNAL_DIR)
            return None, None
        return None, jpath

    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        pfd = os.open(str(proj_path), dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _refuse(422, 'Refusing %s: project path is a symlink or not a directory.' % JOURNAL_DIR) from None
        if not create and exc.errno == errno.ENOENT:
            return None, None
        raise _refuse(422, 'Cannot open project directory for %s: %s.' % (JOURNAL_DIR, exc)) from None
    try:
        try:
            dfd = os.open(JOURNAL_DIR, dir_flags, dir_fd=pfd)
            return dfd, jpath
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _refuse(422, 'Refusing %s: the path is a symlink.' % JOURNAL_DIR) from None
            if exc.errno == errno.ENOENT and not create:
                return None, None
            if exc.errno != errno.ENOENT or not create:
                raise _refuse(422, 'Cannot open %s: %s.' % (JOURNAL_DIR, exc)) from None
        try:
            os.mkdir(JOURNAL_DIR, 0o700, dir_fd=pfd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _refuse(422, 'Cannot create %s: %s.' % (JOURNAL_DIR, exc)) from None
        try:
            dfd = os.open(JOURNAL_DIR, dir_flags, dir_fd=pfd)
            return dfd, jpath
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _refuse(422, 'Refusing %s: the path is a symlink or not a directory.' % JOURNAL_DIR) from None
            raise _refuse(422, 'Cannot open %s: %s.' % (JOURNAL_DIR, exc)) from None
    finally:
        os.close(pfd)


def load_snoozes_with_status(journal, *, max_files=None):
    """Read-only loader of ``<project>/.wait-snoozes/*.json`` returning entries + integrity status.

    Uses directory-relative ``O_NOFOLLOW`` opens on POSIX; never writes. Surfaces loader-limit
    truncation (``incomplete``) and corrupt/unreadable/symlinked entries (``damaged_files``)
    so neither readers nor writers silently drop renewal history.
    """
    empty = {
        'entries': {},
        'comment_ids': {},
        'incomplete': False,
        'skipped_files': 0,
        'damaged_files': [],
        'warnings': [],
    }
    if journal is None:
        return empty
    limit = MAX_JOURNAL_FILES if max_files is None else int(max_files)
    try:
        dfd, root = _open_dir_nofollow(journal, create=False)
    except SnoozeRefusal as exc:
        return {
            'entries': {},
            'comment_ids': {},
            'incomplete': True,
            'skipped_files': 0,
            'damaged_files': [],
            'warnings': [str(exc)],
        }
    if root is None:
        return empty

    grouped = {}
    comment_ids = {}
    damaged = []
    skipped = 0
    incomplete = False
    try:
        try:
            names = sorted(os.listdir(dfd if dfd is not None else str(root)))
        except OSError as exc:
            return {
                'entries': {},
                'comment_ids': {},
                'incomplete': True,
                'skipped_files': 0,
                'damaged_files': [],
                'warnings': ['Cannot list %s: %s' % (JOURNAL_DIR, exc)],
            }
        json_names = [n for n in names if isinstance(n, str) and n.endswith('.json') and not n.startswith('.')]
        if len(json_names) > limit:
            incomplete = True
            skipped = len(json_names) - limit
            json_names = json_names[:limit]

        for name in json_names:
            raw_bytes = None
            if dfd is not None:
                try:
                    open_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
                    fd = os.open(name, open_flags, dir_fd=dfd)
                except OSError:
                    damaged.append(name)
                    continue
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_size > JOURNAL_FILE_LIMIT:
                        damaged.append(name)
                        continue
                    with os.fdopen(fd, 'rb', closefd=False) as fh:
                        raw_bytes = fh.read(JOURNAL_FILE_LIMIT + 1)
                except OSError:
                    damaged.append(name)
                    continue
                finally:
                    os.close(fd)
            else:
                item = root / name
                try:
                    if item.is_symlink() or not item.is_file():
                        damaged.append(name)
                        continue
                    if item.stat().st_size > JOURNAL_FILE_LIMIT:
                        damaged.append(name)
                        continue
                    raw_bytes = item.read_bytes()
                except OSError:
                    damaged.append(name)
                    continue

            if raw_bytes is None or len(raw_bytes) > JOURNAL_FILE_LIMIT:
                damaged.append(name)
                continue
            try:
                data = record_json.loads(raw_bytes.decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError):
                damaged.append(name)
                continue
            payload = _validate_journal_entry(data)
            if payload is None:
                damaged.append(name)
                continue
            if data.get('comment_id') is not None:
                comment_ids[_dedup_snooze_key(payload)] = str(data['comment_id'])
            grouped.setdefault(payload['episode_id'], []).append(payload)
    finally:
        if dfd is not None:
            os.close(dfd)

    for eid in grouped:
        grouped[eid].sort(key=_entry_sort_key)

    warnings = []
    if incomplete:
        warnings.append(
            'Snooze journal %s exceeded loader limit (%d files; %d skipped); active snoozes and '
            'renewal history may be incomplete.' % (JOURNAL_DIR, limit, skipped)
        )
    if damaged:
        warnings.append(
            'Snooze journal %s has %d unreadable or damaged file(s): %s.'
            % (JOURNAL_DIR, len(damaged), ', '.join(damaged[:5]))
        )
    return {
        'entries': grouped,
        'comment_ids': comment_ids,
        'incomplete': incomplete,
        'skipped_files': skipped,
        'damaged_files': sorted(damaged),
        'warnings': warnings,
    }


def load_snoozes(journal):
    """Read-only loader of ``<project>/.wait-snoozes/*.json``. Refuses symlinks; never writes.

    Returns ``{episode_id: [payload, ...]}`` sorted oldest-first by ``(created_at, seq, snooze_id, until)``.
    """
    return load_snoozes_with_status(journal)['entries']


def active_snooze(entries, *, now):
    """Return ``(active_view_or_None, total_snooze_count)`` for one episode at ``now``.

    The latest accepted snooze is authoritative: shortening an active snooze to an earlier
    ``until`` expires at the shortened time and never resurrects a prior longer ``until``.
    """
    if not entries:
        return None, 0
    now_utc = now.astimezone(timezone.utc)
    ordered = sorted(entries, key=_entry_sort_key)
    latest = None
    for p in reversed(ordered):
        if not _valid_suppression_flags(p):
            continue
        try:
            until_dt = lane_state.parse_moment(p['until'], 'until')
        except (ValueError, KeyError, TypeError):
            continue
        latest = (p, until_dt)
        break
    if latest is None:
        return None, len(ordered)
    p, until_dt = latest
    if until_dt <= now_utc:
        return None, len(ordered)
    active = {
        'reason': lane_state.display_reason(p['reason']),
        'until': _iso_utc(until_dt),
        'actor': p.get('actor'),
        'actor_display': p.get('actor_display') or p.get('actor'),
        'waited_on_party': p['waited_on_party'],
        'suppresses_owner_notice': p['suppresses_owner_notice'],
        'created_at': p.get('created_at'),
    }
    return active, len(ordered)


def open_journal_dir(project):
    """Return writable ``<project>/.wait-snoozes/`` for a writer; refuses symlinked dirs."""
    if project is None:
        raise _refuse(422, 'Recording a snooze requires the project directory for %s.' % JOURNAL_DIR)
    dfd, directory = _open_dir_nofollow(project, create=True)
    if dfd is not None:
        os.close(dfd)
    return directory


def write_journal_entry(project, payload, comment_id=None):
    """Atomically write one snooze journal entry to ``<project>/.wait-snoozes/<sha256>.json``.

    Creates the temporary file directly with mode ``0600`` using ``O_CREAT|O_EXCL`` (and
    ``O_NOFOLLOW`` + ``dir_fd`` on POSIX) — never world-readable before a post-write chmod.
    """
    if project is None:
        raise _refuse(422, 'Recording a snooze requires the project directory for %s.' % JOURNAL_DIR)
    dfd, directory = _open_dir_nofollow(project, create=True)
    digest = content_hash(payload)
    entry = {
        'schema_version': 1,
        'kind': JOURNAL_KIND,
        'task': payload['task'],
        'episode_id': payload['episode_id'],
        'comment_id': str(comment_id) if comment_id is not None else None,
        'actor': payload['actor'],
        'payload': payload,
        'sha256': digest,
        'created_at': payload['created_at'],
    }
    target_name = digest + '.json'
    tmp_name = '.snooze-%s.tmp' % uuid.uuid4().hex
    raw = canonical_bytes(entry) + b'\n'
    try:
        if dfd is not None:
            try:
                st = os.lstat(target_name, dir_fd=dfd)
                if stat.S_ISLNK(st.st_mode):
                    raise _refuse(422, 'Refusing to overwrite symlinked snooze journal file.')
            except FileNotFoundError:
                pass
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dfd)
            try:
                view = memoryview(raw)
                written = 0
                while written < len(raw):
                    written += os.write(fd, view[written:])
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.replace(tmp_name, target_name, src_dir_fd=dfd, dst_dir_fd=dfd)
            except OSError as exc:
                try:
                    os.unlink(tmp_name, dir_fd=dfd)
                except OSError:
                    pass
                raise exc
        else:
            target = directory / target_name
            if target.is_symlink():
                raise _refuse(422, 'Refusing to overwrite symlinked snooze journal file.')
            tmp = directory / tmp_name
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
            fd = os.open(str(tmp), flags, 0o600)
            try:
                view = memoryview(raw)
                written = 0
                while written < len(raw):
                    written += os.write(fd, view[written:])
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.replace(str(tmp), str(target))
            except OSError as exc:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise exc
    except SnoozeRefusal:
        raise
    except OSError as exc:
        raise _refuse(422, 'Cannot write snooze journal entry: %s.' % exc) from None
    finally:
        if dfd is not None:
            os.close(dfd)
    return entry


def _audit_snooze_comments(task_comments, task, episode_id):
    """Extract valid ``Kind: wait-snooze-v1`` audit comments for ``(task, episode_id)``.

    Used ONLY for renewal-cap accounting and partial-write reconciliation; NEVER used to
    activate or suppress a wait on plain reads (which remain strictly journal-only).
    """
    found = []
    for c in task_comments or ():
        if not isinstance(c, dict):
            continue
        text = c.get('text')
        if not isinstance(text, str) or not text.startswith(PREFIX):
            continue
        try:
            payload = parse_text(text)
        except ValueError:
            continue
        if payload.get('task') != task or payload.get('episode_id') != episode_id:
            continue
        if not _valid_suppression_flags(payload):
            continue
        native_author = c.get('author')
        embedded_actor = payload.get('actor')
        if not isinstance(native_author, str) or not native_author or native_author != embedded_actor:
            continue
        found.append((str(c['id']) if c.get('id') is not None else None, payload))
    return found


def _dedup_snooze_key(payload):
    sid = payload.get('snooze_id')
    if isinstance(sid, str) and sid:
        return ('id', sid)
    rid = payload.get('request_id')
    if isinstance(rid, str) and rid:
        return ('req', rid)
    return ('hash', content_hash(payload))


def _same_request_semantics(existing_payload, validated, actor):
    return (
        existing_payload.get('task') == validated['task']
        and existing_payload.get('episode_id') == validated['episode_id']
        and existing_payload.get('reason') == validated['reason']
        and existing_payload.get('until') == validated['until']
        and existing_payload.get('actor') == actor
    )


def build_snooze_payload(validated, *, actor, actor_display, waited_on_party, now,
                         snooze_id=None, seq=1):
    """Build the canonical ``wait-snooze-v1`` payload dict."""
    if not isinstance(actor, str) or not ACTOR_RE.fullmatch(actor):
        raise _refuse(422, 'Invalid snooze actor identity.')
    display = str(actor_display or actor)[:128]
    if '\n' in display or '\r' in display or not display.isprintable():
        display = actor[:128]
    payload = {
        'schema_version': 1,
        'task': validated['task'],
        'episode_id': validated['episode_id'],
        'reason': validated['reason'],
        'until': validated['until'],
        'actor': actor,
        'actor_display': display,
        'waited_on_party': bool(waited_on_party),
        'suppresses_owner_notice': not bool(waited_on_party),
        'created_at': _iso_utc(now),
        'snooze_id': snooze_id or uuid.uuid4().hex,
        'seq': int(seq),
    }
    if validated.get('request_id') is not None:
        payload['request_id'] = validated['request_id']
    return payload


def apply(body, *, actor, wait_record, now=None, actor_display=None, caller_user_id=None,
          caller_principal=None, journal=None, existing_entries=None, resolver=None,
          authority_state=None, project=None, is_human_project_owner=False, write_comment=None,
          task_comments=None):
    """Validate, enforce renewal/anti-self-suppression rules, and persist one wait snooze.

    ``write_comment`` (optional callable taking ``(task_id, comment_text)`` -> ``comment_id``)
    writes the reserved ``Kind: wait-snooze-v1`` comment. When ``journal`` is provided, also
    writes the host journal entry under ``<project>/.wait-snoozes/``.

    Partial-write honesty: if ``write_comment`` succeeds and journal persistence then fails,
    raises :class:`SnoozeUncertain` (503) carrying ``comment_id``; a retry with the same
    ``request_id`` reconciles from the existing audit comment without writing a duplicate.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    validated = validate_request(body, now=now)
    if not isinstance(wait_record, dict) or wait_record.get('task') != validated['task'] \
            or wait_record.get('episode_id') != validated['episode_id']:
        raise _refuse(404, 'No matching open wait or silent lane for that task and episode_id.')
    waited_on = is_waited_on_party(
        actor, wait_record, resolver=resolver, caller_user_id=caller_user_id,
        caller_principal=caller_principal, authority_state=authority_state, project=project,
    )
    override = bool(is_human_project_owner and not waited_on)

    journal_status = None
    if existing_entries is not None:
        journal_prior = list(existing_entries)
    elif journal is not None:
        journal_status = load_snoozes_with_status(journal)
        journal_prior = list(journal_status['entries'].get(validated['episode_id'], ()))
    else:
        journal_prior = []

    # Audit comments for reconciliation and renewal-cap accounting.
    audit_pairs = _audit_snooze_comments(task_comments, validated['task'], validated['episode_id'])

    # Idempotent replay / partial-write reconciliation via request_id.
    req_id = validated.get('request_id')
    if req_id is not None:
        for existing in journal_prior:
            if existing.get('request_id') == req_id:
                if not _same_request_semantics(existing, validated, actor):
                    raise _refuse(409, 'Request id %r was already used with a different snooze.' % req_id)
                active, count = active_snooze(journal_prior, now=now)
                cid = None
                if journal_status is not None:
                    cid = journal_status.get('comment_ids', {}).get(_dedup_snooze_key(existing))
                if cid is None:
                    cid = next((c for c, p in audit_pairs if p.get('request_id') == req_id), None)
                return {
                    'payload': existing,
                    'comment_id': cid,
                    'snooze': active,
                    'snooze_count': count,
                    'waited_on_party': bool(existing.get('waited_on_party')),
                    'suppresses_owner_notice': bool(existing.get('suppresses_owner_notice')),
                    'replayed': True,
                    'reconciled': False,
                }
        for existing_cid, existing_payload in audit_pairs:
            if existing_payload.get('request_id') == req_id:
                if not _same_request_semantics(existing_payload, validated, actor):
                    raise _refuse(409, 'Request id %r was already used with a different snooze.' % req_id)
                if journal is not None:
                    try:
                        write_journal_entry(journal, existing_payload, comment_id=existing_cid)
                    except (SnoozeRefusal, OSError) as exc:
                        detail = str(exc).replace(' Nothing was written.', '').strip()
                        raise SnoozeUncertain(
                            'Audit comment %s exists on %s, but reconciling the snooze journal entry failed (%s); '
                            'outcome remains uncertain. That recorded audit comment counts toward the renewal cap '
                            'even though plain waiting reads will not show it until reconciled; retry with the same '
                            'Idempotency-Key / request_id to reconcile without spending another renewal.'
                            % (existing_cid or 'unknown', validated['task'], detail),
                            comment_id=existing_cid,
                        ) from None
                combined = journal_prior + [existing_payload]
                active, count = active_snooze(combined, now=now)
                return {
                    'payload': existing_payload,
                    'comment_id': existing_cid,
                    'snooze': active,
                    'snooze_count': count,
                    'waited_on_party': bool(existing_payload.get('waited_on_party')),
                    'suppresses_owner_notice': bool(existing_payload.get('suppresses_owner_notice')),
                    'replayed': False,
                    'reconciled': True,
                }

    # Fail closed if renewal history could not be loaded completely (unless human-owner override).
    if journal_status is not None and not override:
        if journal_status['incomplete']:
            raise _refuse(
                409,
                'Snooze journal %s hit the loader limit (%d skipped); renewal cap cannot be verified safely.'
                % (JOURNAL_DIR, journal_status['skipped_files']),
            )
        if journal_status['damaged_files']:
            raise _refuse(
                409,
                'Snooze journal %s has damaged or unreadable history (%s); renewal cap cannot be verified safely.'
                % (JOURNAL_DIR, ', '.join(journal_status['damaged_files'][:5])),
            )

    # Combine journal entries and verified audit comments for renewal-cap accounting.
    merged_by_key = {}
    for item in journal_prior:
        merged_by_key[_dedup_snooze_key(item)] = item
    for _cid, item in audit_pairs:
        merged_by_key.setdefault(_dedup_snooze_key(item), item)
    prior_for_cap = list(merged_by_key.values())

    check_renewal_allowed(
        prior_for_cap, until_dt=validated['until_dt'], now=now,
        waited_on_party=waited_on, is_human_project_owner=is_human_project_owner,
    )
    next_seq = max((p.get('seq') for p in prior_for_cap if type(p.get('seq')) is int), default=len(prior_for_cap)) + 1
    payload = build_snooze_payload(
        validated, actor=actor, actor_display=actor_display or actor,
        waited_on_party=waited_on, now=now, seq=next_seq,
    )
    if journal is not None:
        open_journal_dir(journal)
    comment_id = None
    if callable(write_comment):
        comment_id = write_comment(validated['task'], comment_body(payload))
    if journal is not None:
        try:
            write_journal_entry(journal, payload, comment_id=comment_id)
        except (SnoozeRefusal, OSError) as exc:
            if comment_id is not None:
                detail = str(exc).replace(' Nothing was written.', '').strip()
                if req_id is not None:
                    raise SnoozeUncertain(
                        'Audit comment %s was recorded on %s, but persisting the snooze journal entry failed (%s); '
                        'outcome is uncertain. That recorded audit comment counts toward the renewal cap even '
                        'though plain waiting reads will not show it until reconciled; retry with the same '
                        'Idempotency-Key / request_id to reconcile without spending another renewal.'
                        % (comment_id, validated['task'], detail),
                        comment_id=comment_id,
                    ) from None
                raise SnoozeUncertain(
                    'Audit comment %s was recorded on %s, but persisting the snooze journal entry failed (%s); '
                    'outcome is uncertain. That renewal is already spent and cannot be reconciled because this '
                    'request had no request_id; pass --request-id (or Idempotency-Key) when retry recovery is needed.'
                    % (comment_id, validated['task'], detail),
                    comment_id=comment_id,
                ) from None
            raise
    active, count = active_snooze(journal_prior + [payload], now=now)
    return {
        'payload': payload,
        'comment_id': str(comment_id) if comment_id is not None else None,
        'snooze': active,
        'snooze_count': count,
        'waited_on_party': bool(payload['waited_on_party']),
        'suppresses_owner_notice': bool(payload['suppresses_owner_notice']),
        'replayed': False,
        'reconciled': False,
    }


def parse_cli_snooze_args(args):
    """Parse ``waiting snooze TASK --until ISO8601 --reason TEXT [--episode ID] [--request-id ID] [--json]``.

    Covers both ``--opt VALUE`` and ``--opt=VALUE`` spellings; raises ``SnoozeRefusal(422)``
    on unknown options, missing task, or duplicate options.
    """
    tokens = list(args or ())
    if tokens and tokens[0] == 'snooze':
        tokens = tokens[1:]
    task = None
    until = None
    reason = None
    episode_id = None
    request_id = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == '--json':
            i += 1
        elif tok == '--until' or tok.startswith('--until='):
            if until is not None:
                raise _refuse(422, 'Duplicate --until option.')
            if tok == '--until':
                if i + 1 >= len(tokens):
                    raise _refuse(422, '--until requires an ISO-8601 timestamp with offset.')
                until = tokens[i + 1]
                i += 2
            else:
                until = tok.split('=', 1)[1]
                i += 1
        elif tok == '--reason' or tok.startswith('--reason='):
            if reason is not None:
                raise _refuse(422, 'Duplicate --reason option.')
            if tok == '--reason':
                if i + 1 >= len(tokens):
                    raise _refuse(422, '--reason requires text.')
                reason = tokens[i + 1]
                i += 2
            else:
                reason = tok.split('=', 1)[1]
                i += 1
        elif tok == '--episode' or tok.startswith('--episode='):
            if episode_id is not None:
                raise _refuse(422, 'Duplicate --episode option.')
            if tok == '--episode':
                if i + 1 >= len(tokens):
                    raise _refuse(422, '--episode requires an episode id.')
                episode_id = tokens[i + 1]
                i += 2
            else:
                episode_id = tok.split('=', 1)[1]
                i += 1
        elif tok == '--request-id' or tok.startswith('--request-id='):
            if request_id is not None:
                raise _refuse(422, 'Duplicate --request-id option.')
            if tok == '--request-id':
                if i + 1 >= len(tokens):
                    raise _refuse(422, '--request-id requires an identifier.')
                request_id = tokens[i + 1]
                i += 2
            else:
                request_id = tok.split('=', 1)[1]
                i += 1
        elif tok.startswith('-'):
            raise _refuse(422, 'Unknown waiting snooze option: %r.' % tok)
        elif task is None:
            task = tok
            i += 1
        else:
            raise _refuse(422, 'Unexpected extra argument to waiting snooze: %r.' % tok)
    if not task or not IDENTITY_RE.fullmatch(task):
        raise _refuse(422, 'waiting snooze requires a valid TASK id.')
    out = {'task': task, 'until': until, 'reason': reason}
    if episode_id is not None:
        out['episode_id'] = episode_id
    if request_id is not None:
        out['request_id'] = request_id
    return out
