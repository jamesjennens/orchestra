"""Capability records: `Kind: capability-entry-v1` on closed native anchors (.60 slice 1a).

A capability says what a piece of the system is for: its name, aliases and summary,
the requirements and design text it serves, its owner, and where its code and tests
live (docs/CAPABILITY_INDEX_DESIGN.md, the .60 design; kittrial-5bb.67 is slice 1a).
It is one more keyed-entry kind on the shared layers (`keyed_records` and
`keyed_entries`): a closed anchor labelled `capability` /
`capability:draft|accepted|superseded` / `capability-key:<slug>`, append-only
`Kind: capability-entry-v1` revisions and `Kind: capability-acceptance-v1` operator
evidence, with the same compare-and-swap, crash, inert-acceptance and per-entry
isolation rules as the reference catalog (.41).

Meaning is accepted; location is verified (.60 section 4). Slice 1a writes:

- `capability propose|revise --file` (any contributor, a draft);
- `admin.py capability-apply` (operator): a batch of `{key, revision, record_sha256}`
  under one F3 decision, one acceptance record and one receipt per item (keyed
  `(operation_id, key)`), processed in list order, resumable, with per-item results;
  or a direct accepted revision 1 (`operation: "draft"`);
- `admin.py capability-retire` (operator): the newest revision superseded by a
  successor key, with evidence; `replaces` is derived when read;
- `capability propose-alias KEY "PHRASE"` (any contributor, within caps) and
  `admin.py capability-alias-reject` (operator): `Kind: capability-alias-v1` records.

A pending alias is only ever a **candidate**: it lifts its capability in `find`, never
an exact match; an operator folds it into the next accepted revision's `aliases`, or
rejects it. Caps are keyed on the resolved person. Over the SSH endpoint the native
author of a comment is the actor the caller declared, so it proves nothing: the
endpoint route always writes `identity: unverified`, and every such proposer shares
one strict pool. Only the operator shell route (`admin.py capability-alias-propose`,
allowlist checked) writes `verified` (`operator:<actor>`), and a reader counts a
record as verified only when the record says so AND its stored native author is that
allowlisted operator (the reserved-prefix guard keeps contributors from writing such a
record raw). Attribution beyond operators arrives with kittrial-5bb.68 (.58's actor
map, and HTTP once the actor is bound to the principal), which will also set
`submitted_by_agent` (always `false` until then).
There is no demotion: an accepted revision is never weakened or withdrawn in place. The
operator either supersedes the key with a named successor (`admin.py capability-retire`) or
accepts a later revision of it (.60 section 4).

Verification (slice 1b, kittrial-5bb.69) lives in `capability_verification.py`: the
record, the two write routes and the trust rules. This module reads those records
with the entry and reports each revision's `verification` (`verified`, `reported`,
`drifted`, `unverified` or `superseded-revision`) on `get`, `list` and `find`.
Summaries and alias text are untrusted: they never enter an error message, and every
excerpt carries `trust`.
"""
import json
import re
import time
import unicodedata
from pathlib import Path

import capability_verification as verification
import keyed_entries
import keyed_records as core
import record_json
from capabilities import (
    CANDIDATE_FLOOR,
    PENDING_ALIAS_LIFT,
    bm25_document,
    bm25_scores,
    normalized as normalize,
    safe_relpath,
    split_pointer,
    stems,
    words,
)
from coordination import atomic, identifier
from export_requirements import parse_json
from keyed_entries import (BATCH_FIELDS, BATCH_MAX, BATCH_YIELD_SECONDS, CONTRIBUTOR_OPERATIONS, ITEM_FIELDS,
                           NATIVE_FAILURES, item_operation_id, read_labelled)
from recovery import configured_operators
from requirements import SHA256_TEXT, canonical_bytes, content_hash, load_json
from reserved_comments import (CAPABILITY_ACCEPTANCE_PREFIX as ACCEPTANCE_PREFIX,
                               CAPABILITY_ALIAS_PREFIX as ALIAS_PREFIX,
                               CAPABILITY_ENTRY_PREFIX as ENTRY_PREFIX, is_record_anchor)

TYPE_LABEL = 'capability'
STATE_LABEL = {'draft': 'capability:draft', 'accepted': 'capability:accepted',
               'superseded': 'capability:superseded'}
KEY_LABEL = 'capability-key:'
JOURNAL = '.capability-requests'
KEY = re.compile(r'[a-z][a-z0-9]*(?:\.[a-z0-9][a-z0-9-]*)+')
KEY_MAX = 80
NAME_MAX = 120
SUMMARY_MAX = 1200
ALIAS_MAX = 80
ALIASES_MAX = 32
POINTER_MAX = 400
CODE_MAX, TESTS_MAX, ANCHORS_MAX, REQUIREMENTS_MAX = 32, 32, 16, 16
TAG = re.compile(r'[a-z][a-z0-9-]{0,31}')
TAGS_MAX = 8
PHRASE_MAX = 200
FIND_LIMIT = (1, 20)
LIST_LIMIT_MAX = 100
ACCOUNT = re.compile(r'account:[A-Za-z0-9][A-Za-z0-9_.@-]{0,95}')
PERSON = re.compile(r"person:[A-Za-z0-9](?:[A-Za-z0-9 _.'-]{0,94}[A-Za-z0-9_.'])?")
SESSION_MARKER = re.compile(r'session-[0-9a-f]{4}|/session[0-9]*(?:$|/)|(?:^|[^A-Za-z0-9])session[0-9]+$',
                            re.IGNORECASE)
REQUIREMENT_KEY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}')
ENTRY_FIELDS = ('schema_version', 'key', 'revision', 'name', 'aliases', 'summary', 'requirements', 'anchors',
                'code', 'tests', 'owner', 'tags', 'acceptance_state', 'successor', 'sha256')
ENTRY_V2_PREFIX = 'Kind: capability-entry-v2\n'
CONTENT_FIELDS = ('key', 'name', 'aliases', 'summary', 'requirements', 'anchors', 'code', 'tests', 'owner',
                  'tags', 'interfaces')
ALIAS_FIELDS = ('schema_version', 'key', 'alias', 'normalized', 'action', 'evidence', 'reason', 'submitter',
                'at', 'sha256')
SUBMITTER_FIELDS = ('actor', 'person', 'identity', 'submitted_by_agent')
# Pending aliases allowed (.60 section 6), keyed on the resolved person.
CAP_PERSON_CAPABILITY, CAP_PERSON_PROJECT = 3, 50
CAP_UNVERIFIED_CAPABILITY, CAP_UNVERIFIED_PROJECT = 1, 10
CAP_CAPABILITY = 20
REASON_MAX = 400
ANCHOR_TITLE = 'Capability %s'
ANCHOR_DESCRIPTION = ('Capability index entry %s. Read it with `capability get %s`; its record comments are '
                      'authoritative. This anchor is not a work item.')


# -- field validation ------------------------------------------------------------------

def valid_key(value, where='key'):
    if not isinstance(value, str) or len(value) > KEY_MAX or not KEY.fullmatch(value):
        raise ValueError('%s must be a lowercase dotted key such as review.structured-contribution (at most %d '
                         'characters)' % (where, KEY_MAX))
    return value


def _bounded_text(value, where, limit):
    core.text(value, where)
    if len(value) > limit:
        raise ValueError('%s must be at most %d characters' % (where, limit))
    return value


def valid_alias_text(value, where='alias'):
    """At most 80 printable characters; no control, format or separator but the ASCII space."""
    if not isinstance(value, str) or not value.strip() or len(value) > ALIAS_MAX \
            or any(unicodedata.category(ch)[0] in 'CZ' and ch != ' ' for ch in value):
        raise ValueError('%s must be at most %d printable characters, with no control, format or separator '
                         'character other than the space' % (where, ALIAS_MAX))
    if not normalize(value):
        raise ValueError('%s must contain at least one word' % where)
    return value


def valid_owner(value, required):
    if value is None:
        if required:
            raise ValueError('an accepted capability needs an owner, account:<uid> or person:<name>')
        return value
    if not isinstance(value, str) or not (ACCOUNT.fullmatch(value) or PERSON.fullmatch(value)):
        raise ValueError('owner must be a durable identity, account:<uid> or person:<name>')
    if SESSION_MARKER.search(value):
        raise ValueError('owner must be a durable identity, not a session actor; use account:<uid> or '
                         'person:<name>')
    return value


def _pointers(value, where, limit, shapes):
    """A unique list of .61-syntax pointers; `shapes` names the allowed separators."""
    if not isinstance(value, list) or len(value) > limit or len(set(map(str, value))) != len(value):
        raise ValueError('%s must be at most %d unique pointers' % (where, limit))
    for pointer in value:
        if not isinstance(pointer, str) or len(pointer) > POINTER_MAX or \
                any(unicodedata.category(ch)[0] in 'CZ' and ch != ' ' for ch in pointer):
            raise ValueError('%s holds an invalid pointer' % where)
        rel, separator, target = split_pointer(pointer)
        if safe_relpath(rel) is None or separator not in shapes or (separator and not target.strip()):
            raise ValueError('%s holds an invalid pointer (expected %s)' % (where, ' or '.join(
                {'::': 'file::Qualified.name', '#': 'file.md#anchor', '': 'file'}[shape] for shape in shapes)))
    return value


def valid_requirements(value):
    if not isinstance(value, list) or len(value) > REQUIREMENTS_MAX:
        raise ValueError('requirements must be at most %d {key, revision?} links' % REQUIREMENTS_MAX)
    seen = set()
    for item in value:
        if not isinstance(item, dict) or not set(item) <= {'key', 'revision'} or 'key' not in item \
                or not isinstance(item['key'], str) or not REQUIREMENT_KEY.fullmatch(item['key']):
            raise ValueError('requirements entries must be {key, revision?} with a requirement key')
        if 'revision' in item:
            core.positive_int(item['revision'], 'requirements revision')
        if item['key'] in seen:
            raise ValueError('requirements must not repeat a key')
        seen.add(item['key'])
    return value


def valid_tags(value):
    if not isinstance(value, list) or len(value) > TAGS_MAX or len(set(map(str, value))) != len(value) \
            or any(not isinstance(tag, str) or not TAG.fullmatch(tag) for tag in value):
        raise ValueError('tags must be at most %d unique lowercase slugs' % TAGS_MAX)
    return value


def valid_aliases(value):
    if not isinstance(value, list) or len(value) > ALIASES_MAX:
        raise ValueError('aliases must be at most %d phrases' % ALIASES_MAX)
    for alias in value:
        valid_alias_text(alias, 'aliases entry')
    if len({normalize(alias) for alias in value}) != len(value):
        raise ValueError('aliases must not repeat a phrase')
    return value


def validate_entry(record):
    """The closed `capability-entry-v1` schema (.60 section 3.2), time-independent."""
    if not isinstance(record, dict) or set(record) != (set(ENTRY_FIELDS) | ({'interfaces'} if record.get('schema_version') == 2 else set())):
        raise ValueError('capability entry has the wrong field set')
    if type(record['schema_version']) is not int or record['schema_version'] not in (1, 2):
        raise ValueError('schema_version must be the integer 1 or 2')
    if record['schema_version'] == 2:
        from interface_records import valid_interfaces
        valid_interfaces(record['interfaces'])
    valid_key(record['key'])
    core.positive_int(record['revision'], 'revision')
    _bounded_text(record['name'], 'name', NAME_MAX)
    valid_aliases(record['aliases'])
    _bounded_text(record['summary'], 'summary', SUMMARY_MAX)
    valid_requirements(record['requirements'])
    _pointers(record['anchors'], 'anchors', ANCHORS_MAX, ('#',))
    _pointers(record['code'], 'code', CODE_MAX, ('::',))
    _pointers(record['tests'], 'tests', TESTS_MAX, ('::', ''))
    state = record['acceptance_state']
    if state not in STATE_LABEL:
        raise ValueError('acceptance_state must be draft, accepted or superseded')
    valid_owner(record['owner'], required=state != 'draft')
    valid_tags(record['tags'])
    if state == 'superseded':
        valid_key(record['successor'], 'successor')
    elif record['successor'] is not None:
        raise ValueError('successor is set only on a retirement revision')
    if content_hash(record) != record['sha256']:
        raise ValueError('capability entry content hash mismatch')
    return record


def parse_entry(body):
    if not isinstance(body, str) or not body.startswith((ENTRY_PREFIX, ENTRY_V2_PREFIX)):
        return None
    prefix = ENTRY_V2_PREFIX if body.startswith(ENTRY_V2_PREFIX) else ENTRY_PREFIX
    rest = body[len(prefix):]
    try:
        record = parse_json(rest)
        if record.get('schema_version') != (2 if prefix == ENTRY_V2_PREFIX else 1):
            return None
        validate_entry(record)
        if canonical_bytes(record).decode('utf-8') != rest:
            return None
    except (ValueError, TypeError, KeyError, UnicodeDecodeError):
        return None
    return record


def entry_record(payload, revision, acceptance_state):
    record = {'schema_version': 1, 'key': payload['key'], 'revision': revision, 'name': payload['name'],
              'aliases': list(payload.get('aliases', [])), 'summary': payload['summary'],
              'requirements': list(payload.get('requirements', [])), 'anchors': list(payload.get('anchors', [])),
              'code': list(payload.get('code', [])), 'tests': list(payload.get('tests', [])),
              'owner': payload.get('owner'), 'tags': list(payload.get('tags', [])),
              'acceptance_state': acceptance_state, 'successor': None}
    if 'interfaces' in payload:
        record.update(schema_version=2, interfaces=payload['interfaces'])
    record['sha256'] = content_hash(record)
    validate_entry(record)
    return record


def _validate_content(payload, collect=False):
    errors = []

    def reject(field, hint, message):
        if not collect:
            raise ValueError(message)
        errors.append({'field': field, 'message': message, 'hint': hint})

    def check(field, hint, call):
        try:
            call()
        except (ValueError, TypeError, KeyError) as error:
            reject(field, hint, str(error))

    for name, limit in (('name', NAME_MAX), ('summary', SUMMARY_MAX)):
        if name not in payload:
            reject(name, 'Add a nonempty %s of at most %d characters.' % (name, limit),
                   'capability payload is missing field ' + name)
        else:
            check(name, 'Use a nonempty %s of at most %d characters.' % (name, limit),
                  lambda name=name, limit=limit: _bounded_text(payload[name], name, limit))
    check('aliases', 'Use at most %d unique printable search phrases.' % ALIASES_MAX,
          lambda: valid_aliases(payload.get('aliases', [])))
    check('requirements', 'Use unique {key, revision?} links to existing requirement records.',
          lambda: valid_requirements(payload.get('requirements', [])))
    check('anchors', 'Use at most %d unique file.md#heading pointers.' % ANCHORS_MAX,
          lambda: _pointers(payload.get('anchors', []), 'anchors', ANCHORS_MAX, ('#',)))
    check('code', 'Use at most %d unique file.py::Qualified.name pointers.' % CODE_MAX,
          lambda: _pointers(payload.get('code', []), 'code', CODE_MAX, ('::',)))
    check('tests', 'Use at most %d unique test file or file.py::Qualified.name pointers.' % TESTS_MAX,
          lambda: _pointers(payload.get('tests', []), 'tests', TESTS_MAX, ('::', '')))
    check('owner', 'Use account:<uid> or person:<name>, never a session actor.',
          lambda: valid_owner(payload.get('owner'), required=payload.get('operation') == 'draft'))
    check('tags', 'Use at most %d unique lowercase slugs.' % TAGS_MAX,
          lambda: valid_tags(payload.get('tags', [])))
    if 'interfaces' in payload:
        from interface_records import valid_interfaces
        check('interfaces', 'Use at most 32 pinned {iface, role} links.', lambda: valid_interfaces(payload['interfaces']))
    return errors


def touches_interfaces(payload, run, operators=None):
    """Conservative pre-lock selector; the writer rechecks immutable revisions and CAS.

    A stale v1 selection cannot replace an intervening v2 draft: ordinary project-
    locked CAS refuses it. Withdrawals (including v2 -> v1) participate as well.
    """
    if not isinstance(payload,dict):return True
    if 'items' in payload:
        items=payload['items']
        if (not isinstance(items,list) or not 1 <= len(items) <= keyed_entries.BATCH_MAX
                or any(not isinstance(item,dict) for item in items)):return True
        return any(touches_interfaces(dict(item,operation='accept'),run,operators) for item in items)
    if 'interfaces' in payload:return True
    if payload.get('operation')=='propose':return False
    if payload.get('operation') not in ('revise','accept','retire','draft'):return False
    if not isinstance(payload.get('key'),str):return True
    try:
        rows=KIND.read_key_rows(run,payload['key'])
        entries,incomplete=KIND.catalog(rows,operators or ())
        if incomplete or any(e['state'] in ('malformed','unsupported','conflicted') for e in entries):return True
        return any('interfaces' in record for entry in entries
                   for record in (entry.get('record'),entry.get('proposed')) if record is not None)
    except (ValueError,OSError,RuntimeError):return True


def _pre_write(payload, run, operators=None, project=None):
    """Reads before the journal: requirement links, and a retirement's successor."""
    if payload['operation'] in ('propose', 'revise', 'draft'):
        if 'interfaces' in payload and project is not None:
            from interface_records import valid_interfaces
            valid_interfaces(payload['interfaces'],Path(project).name)
        check_requirements(payload.get('requirements') or [], run)
    if payload['operation'] == 'retire':
        check_successor(payload['key'], payload['successor'], read_key_and_retired(run, payload['successor']),
                        operators)


def check_requirements(links, run):
    """Each `{key, revision?}` names an existing requirement record (and revision)."""
    if not links:
        return
    from requirement_records import existing_revisions as requirement_revisions
    known = {}
    active = set()
    for row in read_labelled(run, 'requirement'):
        try:
            keys = set()
            for revision, record in requirement_revisions(row).items():
                if record.get('key'):
                    known.setdefault(record['key'], set()).add(revision)
                    keys.add(record['key'])
            from requirement_owner_records import state_ledger
            if state_ledger(row)[0] is None:
                active.update(keys)
        except ValueError:
            continue   # a malformed requirement record cannot be linked
    bad = [link['key'] for link in links
           if link['key'] not in known or ('revision' in link and link['revision'] not in known[link['key']])
           or ('revision' not in link and link['key'] not in active)]
    if bad:
        raise ValueError('Unknown requirement link(s) %s: each must name an existing requirement record key (and '
                         'revision, when given)' % ', '.join(bad))


def newest_revisions(rows, operators=None):
    """key -> the newest revision record of every readable anchor, whatever its acceptance.

    Each anchor is read as `KIND.live_row` sees it, without the comments applied
    operator voids name (`operators` is the deployment allowlist)."""
    newest = {}
    for row in rows:
        if not isinstance(row, dict) or TYPE_LABEL not in (row.get('labels') or []):
            continue
        row = KIND.live_row(row, operators)[0]
        if not is_record_anchor(row):
            continue
        try:
            revisions = KIND.existing_revisions(row)
        except ValueError:
            continue
        if revisions:
            record = revisions[max(revisions)]
            newest[record['key']] = record
    return newest


def read_key_and_retired(run, key):
    """One key's rows plus every retired capability: all `get` and a retirement need.

    `replaces` and the successor chain are found among rows labelled
    `capability:superseded`, so neither reads the whole catalog.
    """
    rows = KIND.read_key_rows(run, key)
    seen = {row['id'] for row in rows}
    retired = [task for task in KIND.listed_ids(run, ['--label', STATE_LABEL['superseded']]) if task not in seen]
    return rows + KIND.shown(run, retired)


def check_successor(key, successor, rows, operators=None):
    """The successor is an existing capability, and following successors never returns to `key`."""
    # A duplicated successor is ambiguous: every write on it is refused until an operator
    # reconciles its anchors, and a retirement must not point at it either (kittrial-5bb.91).
    KIND.require_unique_key(rows, successor)
    newest = newest_revisions(rows, operators)
    if successor not in newest:
        raise ValueError('Unknown successor capability %s' % successor)
    seen, current = {key}, successor
    for _ in range(64):
        if current in seen:
            raise ValueError('Retiring %s in favour of %s would create a retirement cycle' % (key, successor))
        seen.add(current)
        record = newest.get(current)
        if record is None or record.get('acceptance_state') != 'superseded':
            return
        current = record['successor']
    raise ValueError('The successor chain from %s is too long' % successor)


def _newest(entry):
    """The revision a reader describes: the accepted one, else the newest draft, else the newest of any state."""
    if not entry or entry['state'] == 'conflicted':
        return None
    return entry.get('record') or entry.get('proposed') or entry.get('newest')


# -- alias records ---------------------------------------------------------------------------

def parse_alias(body):
    """The `capability-alias-v1` record iff it passes its full schema."""
    if not isinstance(body, str) or not body.startswith(ALIAS_PREFIX):
        return None
    rest = body[len(ALIAS_PREFIX):]
    try:
        record = parse_json(rest)
        if not isinstance(record, dict) or set(record) != set(ALIAS_FIELDS):
            return None
        if type(record['schema_version']) is not int or record['schema_version'] != 1:
            return None
        valid_key(record['key'])
        valid_alias_text(record['alias'])
        if record['normalized'] != normalize(record['alias']):
            return None
        if record['action'] == 'propose':
            if record['reason'] is not None:
                return None
            if record['evidence'] is not None:
                _pointers([record['evidence']], 'evidence', 1, ('::', '#', ''))
        elif record['action'] == 'reject':
            if record['evidence'] is not None:
                return None
            _bounded_text(record['reason'], 'reason', REASON_MAX)
        else:
            return None
        submitter = record['submitter']
        if not isinstance(submitter, dict) or set(submitter) != set(SUBMITTER_FIELDS):
            return None
        identifier(submitter['actor'])
        if submitter['identity'] not in ('verified', 'unverified') or submitter['submitted_by_agent'] is not False:
            return None
        if (submitter['identity'] == 'verified') != isinstance(submitter['person'], str):
            return None
        if not isinstance(record['at'], str) or not record['at'].strip():
            return None
        if content_hash(record) != record['sha256'] or canonical_bytes(record).decode('utf-8') != rest:
            return None
    except (ValueError, TypeError, KeyError, UnicodeDecodeError):
        return None
    return record


def submitter_for(actor, verified, person=None):
    """The attribution block. `verified` is decided by the ROUTE, never by the actor's name:
    only the operator shell route, after its allowlist check, or the HTTP service after
    live authority verification, passes True (review 01a0fc55)."""
    resolved = (person if isinstance(person, str) and person
                else core.http_actor_account(actor) or 'operator:' + actor) if verified else None
    return {'actor': actor, 'person': resolved,
            'identity': 'verified' if verified else 'unverified', 'submitted_by_agent': False}


def alias_record(key, alias, action, actor, verified, evidence=None, reason=None, person=None):
    record = {'schema_version': 1, 'key': key, 'alias': alias, 'normalized': normalize(alias), 'action': action,
              'evidence': evidence, 'reason': reason, 'submitter': submitter_for(actor, verified, person=person),
              'at': core.now()}
    record['sha256'] = content_hash(record)
    body = ALIAS_PREFIX + canonical_bytes(record).decode('utf-8')
    if parse_alias(body) != record:
        raise ValueError('Refusing to write an alias record that does not pass its own schema')
    return record, body


def _read_alias(view, body, comment):
    """One alias record in native order; a malformed one is reported, never fatal to the entry."""
    record = parse_alias(body)
    if record is None:
        view['warnings'].append({'code': 'malformed-alias', 'detail': 'alias record %s is malformed and ignored'
                                                                      % comment.get('id')})
        return
    view.setdefault('alias_records', []).append((record, comment.get('author'), comment.get('id')))


def alias_state(view, operators):
    """(pending, rejected) alias proposals for one entry, from records in native order.

    A proposal is pending until a later reject record with the same normalised text, or
    until the accepted revision's `aliases` hold it (folded). A record counts as verified
    (and a reject takes effect) only when it says `identity: verified` AND its stored
    native author is the record's actor AND that actor is on the operator allowlist (or
    is a verified HTTP actor). The author alone is not enough: over SSH it is whatever
    actor the caller declared.
    """
    def trusted(record, author):
        return (record['submitter']['identity'] == 'verified' and author == record['submitter']['actor']
                and (author in allowlist or core.http_actor_account(author) is not None))

    allowlist = configured_operators(operators if operators is not None else ())
    accepted = {normalize(alias) for alias in ((view.get('record') or {}).get('aliases') or [])}
    pending, rejected = {}, set()
    for record, author, comment_id in view.get('alias_records', []):
        if record['key'] != view['key']:
            continue
        if record['action'] == 'reject':
            if trusted(record, author):
                rejected.add(record['normalized'])
                pending.pop(record['normalized'], None)
            continue
        if record['normalized'] in accepted or record['normalized'] in rejected \
                or record['normalized'] in pending:
            continue
        verified = trusted(record, author)
        http_person = ((record['submitter'].get('person') or core.http_actor_account(author))
                       if verified and author not in allowlist else None)
        pending[record['normalized']] = {'alias': record['alias'], 'normalized': record['normalized'],
                                         'person': (http_person or 'operator:' + author) if verified else None,
                                         'identity': 'verified' if verified else 'unverified',
                                         'actor': author, 'comment_id': comment_id, 'evidence': record['evidence']}
    return list(pending.values()), rejected


# -- the kind ---------------------------------------------------------------------------------------

KIND = keyed_entries.AnchoredKind(
    noun='capability', title='Capability', command='capability', type_label=TYPE_LABEL, state_labels=STATE_LABEL,
    key_prefix=KEY_LABEL, family='capability-', entry_prefix=ENTRY_PREFIX, acceptance_prefix=ACCEPTANCE_PREFIX,
    entry_prefixes=(ENTRY_PREFIX, ENTRY_V2_PREFIX),
    entry_prefix_for=lambda record: ENTRY_V2_PREFIX if record['schema_version'] == 2 else ENTRY_PREFIX,
    journal=JOURNAL, source='capability-apply', accept_action='accept a capability',
    apply_command='admin.py capability-apply', reconcile_command='admin.py capability-reconcile',
    anchor_title=ANCHOR_TITLE, anchor_description=ANCHOR_DESCRIPTION,
    close_reason='capability index anchor (not a work item)',
    valid_key=lambda value, where='key': valid_key(value, where), parse_entry=lambda body: parse_entry(body),
    validate_entry=lambda record: validate_entry(record),
    entry_record=lambda payload, revision, state: entry_record(payload, revision, state),
    validate_content=_validate_content, collecting_content=True, write_time_rules=lambda record: None,
    content_fields=CONTENT_FIELDS, pre_write=lambda payload, run, operators, project=None: _pre_write(payload, run, operators, project),
    extra_records={'capability-alias': _read_alias, 'capability-verification': verification.read_record},
    extra_parsers={'capability-alias': parse_alias, 'capability-verification': verification.parse},
    supports_retire=True,
)
SPEC = KIND.spec
key_label = KIND.key_label
read_rows = KIND.read_rows
existing_revisions = KIND.existing_revisions
anchor_for = KIND.anchor_for
entry_comment = KIND.entry_comment
write_payload = KIND.write_payload


def validation_payloads(args, attachments):
    """One propose payload or a bare list, each decoded by the ordinary write path."""
    rest = [token for token in args[1:] if token != '--json'] if args else []
    if not args or args[0] != 'validate' or len(rest) != 1 or not rest[0].startswith('@attachment:'):
        raise ValueError('capability validate takes --file entry.json')
    item = (attachments or {}).get(rest[0].partition(':')[2])
    if not isinstance(item, dict) or item.get('flag') not in ('--file', '-f') or not isinstance(item.get('text'), str):
        raise ValueError('capability validate takes --file entry.json')
    document = parse_json(item['text'])
    if isinstance(document, dict):
        return [write_payload(['propose', rest[0]], attachments)]
    if not isinstance(document, list):
        raise ValueError('capability validate file must contain one payload object or a list of payloads')
    if len(document) > 100:
        raise ValueError('capability validate accepts at most 100 payloads in one file')
    payloads = []
    for entry in document:
        text = json.dumps(entry, ensure_ascii=False)
        try:
            payloads.append(write_payload(['propose', '@attachment:item'], {
                'item': {'flag': '--file', 'text': text}}))
        except ValueError as error:
            payloads.append(error)
    return payloads


def validate(args, attachments, run, operators):
    """Read-only propose preflight; collect field errors without taking a lock or writing."""
    items = []
    for index, payload in enumerate(validation_payloads(args, attachments)):
        if isinstance(payload, ValueError):
            items.append({'index': index, 'key': None, 'revision': None, 'state': None, 'valid': False,
                          'errors': [{'field': 'payload', 'message': str(payload),
                                      'hint': 'Make every list item a propose payload object without an operation field.'}],
                          'pointer_values': {name: [] for name in ('code', 'tests', 'anchors')}})
            continue
        errors = KIND.validate_payload(payload, collect=True)
        fields = {error['field'] for error in errors}
        if 'requirements' not in fields:
            try:
                KIND.pre_write(payload, run, operators)
            except ValueError as error:
                errors.append({'field': 'requirements', 'message': str(error),
                               'hint': 'Link existing active requirement keys and revisions, or remove the link.'})
        if not {'key', 'operation_id'} & fields:
            try:
                core.current_key_preflight(payload, run, KIND.write_spec(operators, run))
            except ValueError as error:
                errors.append({'field': 'key', 'message': str(error),
                               'hint': 'Choose an unused capability key, or reconcile the existing anchor.'})
        items.append({'index': index, 'key': payload.get('key') if isinstance(payload.get('key'), str) else None,
                      'revision': payload.get('revision', 1), 'state': 'draft' if not errors else None,
                      'valid': not errors, 'errors': errors,
                      'pointer_values': {name: payload.get(name) for name in ('code', 'tests', 'anchors')}})
    valid = all(item['valid'] for item in items)
    return {'schema': 'capability-validate-v1', 'contract': 'cli-contract-v1', 'valid': valid, 'items': items,
            'summary': {'items': len(items), 'valid': sum(item['valid'] for item in items),
                        'invalid': sum(not item['valid'] for item in items),
                        'errors': sum(len(item['errors']) for item in items)}}


def pointers_validation_of(record, accepted=False, verification_state=None, attested_by=None):
    """Explicit description of how capability pointers (`code`, `tests`, `anchors`, `requirements`) were validated."""
    if not isinstance(record, dict):
        return None
    vstate = verification_state or 'unverified'
    checkout_validated = (vstate == 'verified')
    if vstate == 'attested':
        who = attested_by or 'a coordinator'
        note = (
            "Pointer resolution was attested over the web by %s; no repository checkout check ran on the server "
            "(run capability check --repo . in a checkout for a host-verified check)." % who
        )
    elif checkout_validated:
        note = (
            "Pointer syntax (code, tests, anchors) and requirement links were validated, and a trusted verification "
            "check against a repository checkout is recorded."
        )
    elif accepted:
        note = (
            "The web service has no checkout of the project's repository; pointer syntax (code, tests, anchors) and "
            "requirement links were validated, and the accepted record is marked unverified until capability check "
            "or POST .../verify records a check against a checkout."
        )
    else:
        note = (
            "The web service has no checkout of the project's repository; pointer syntax (code, tests, anchors) and "
            "requirement links were validated (unverified against a checkout)."
        )
    return {
        'checked': 'web-coordinator-attested' if vstate == 'attested' else 'syntax-and-requirements',
        'requirements_validated': True,
        'checkout_validated': checkout_validated,
        'verification_state': vstate,
        'note': note,
    }


def apply_native(payload, actor, run, project, operator=False, operators=None,
                 web_coordinator=False, party_check=None, web_service=False):
    """Caller holds the canonical project lock. Contributors propose and revise drafts;
    the operator route (or web coordinator) accepts drafts, writes a direct accepted
    revision 1, or retires a key."""
    seen = {}
    outcome = KIND.apply_native(payload, actor, run, project, operator=operator,
                                operators=operators, web_coordinator=web_coordinator,
                                party_check=party_check, seen=seen,
                                web_service=web_service)
    if web_coordinator or web_service:
        op = payload.get('operation') if isinstance(payload, dict) else None
        if op in ('accept', 'retire'):
            rec = seen.get('record')
            if rec is not None:
                outcome['sha256'] = rec['sha256']
                outcome['pointers_validation'] = pointers_validation_of(
                    rec, accepted=(op == 'accept'), verification_state='unverified')
        elif op == 'draft':
            rec = entry_record(payload, 1, 'accepted')
            outcome['sha256'] = rec['sha256']
            outcome['pointers_validation'] = pointers_validation_of(
                rec, accepted=True, verification_state='unverified')
        elif op in ('propose', 'revise'):
            rec = entry_record(payload, outcome.get('revision', 1), 'draft')
            outcome['sha256'] = rec['sha256']
            outcome['pointers_validation'] = pointers_validation_of(
                rec, accepted=False, verification_state='unverified')
    return outcome


def reconcile(project, operation_id, actor, reason, disposition, run, issue_id=None, operators=None):
    """Operator-only: resolve a stuck `.capability-requests/` receipt from native state. `operators`
    (the deployment allowlist) decides which operator voids apply when `complete` confirms
    the anchor holds a live record."""
    return KIND.reconcile(project, operation_id, actor, reason, disposition, run, issue_id=issue_id,
                          operators=operators)


# -- batch acceptance (.60 section 4) ----------------------------------------------------------------

def validate_batch(payload):
    return KIND.validate_batch(payload)


def apply_batch(payload, actor, run, project, operators=None, lock=None):
    """`admin.py capability-apply` with `items`: accept a batch under one F3 decision
    (.60 section 4). The batch itself is the shared `AnchoredKind.apply_batch`, which the
    reference catalog uses too (kittrial-5bb.98)."""
    return KIND.apply_batch(payload, actor, run, project, operators=operators, lock=lock)


# -- aliases ---------------------------------------------------------------------------------------

def propose_alias(key, alias, actor, run, operators, evidence=None, operator=False, verified=False, person=None,
                  web_service=False):
    """`capability propose-alias KEY "PHRASE" [--evidence POINTER]`: a capped candidate alias.

    `operator=True` is the operator shell route (`admin.py capability-alias-propose`):
    the allowlist is checked first and the record is written `verified`. `verified=True`
    is the HTTP service route after live authority verification. The SSH endpoint route
    passes neither, whatever actor name the caller declares.

    Natively idempotent: the record itself is the receipt, so an identical pending
    proposal is returned instead of written twice. Refusals name the cap; none quotes
    another capability's text.
    """
    if operator:
        core.require_configured_operator(actor, operators, 'propose a verified capability alias')
    is_verified = bool(operator or verified)
    valid_key(key)
    valid_alias_text(alias)
    if evidence is not None:
        _pointers([evidence], 'evidence', 1, ('::', '#', ''))
    rows = KIND.read_rows(run)
    KIND.require_unique_key(rows, key)
    entries, _ = catalog(rows, operators)
    target = next((entry for entry in entries if entry['key'] == key), None)
    if target is None or target['state'] in ('malformed', 'unsupported'):
        raise ValueError('Unknown capability key %s; use capability list or capability find' % key)
    if target['state'] == 'superseded':
        raise ValueError('Capability %s is retired; propose the alias on its successor' % key)
    phrase = normalize(alias)
    for entry in entries:
        if entry['key'] == key or entry['state'] in ('malformed', 'unsupported'):
            continue
        record = _newest(entry) or {}
        taken = {normalize(entry['key']), normalize(record.get('name') or '')}
        taken |= {normalize(item) for item in ((entry.get('record') or {}).get('aliases') or [])}
        if phrase in taken:
            raise ValueError('The alias collides with the key, name or an accepted alias of capability %s'
                             % entry['key'])
    record = _newest(target) or {}
    if phrase in {normalize(key), normalize(record.get('name') or '')} | \
            {normalize(item) for item in ((target.get('record') or {}).get('aliases') or [])}:
        raise ValueError('Capability %s already matches that phrase exactly' % key)
    if phrase in {normalize(item) for item in record.get('aliases') or []}:
        raise ValueError('Capability %s already carries that phrase in its newest revision' % key)
    pending = {item['normalized']: item for item in target['aliases_pending']}
    submitter = submitter_for(actor, is_verified, person=person)
    if phrase in pending:
        out = {'key': key, 'alias': pending[phrase]['alias'], 'state': 'proposed', 'reconciled': True,
               'comment_id': pending[phrase]['comment_id']}
        if web_service:
            out['proposer_party'] = submitter.get('person')
        return out
    if phrase in target['aliases_rejected']:
        raise ValueError('That alias was rejected for capability %s by an operator' % key)
    mine = lambda item: (item['person'] == submitter['person']) if submitter['identity'] == 'verified' \
        else item['identity'] == 'unverified'
    on_target = [item for item in target['aliases_pending'] if mine(item)]
    in_project = [item for entry in entries for item in entry.get('aliases_pending') or [] if mine(item)]
    if len(target['aliases_pending']) >= CAP_CAPABILITY:
        raise ValueError('Capability %s already has %d pending aliases (the per-capability cap); an operator must '
                         'fold or reject some first' % (key, CAP_CAPABILITY))
    if submitter['identity'] == 'verified':
        if len(on_target) >= CAP_PERSON_CAPABILITY or len(in_project) >= CAP_PERSON_PROJECT:
            raise ValueError('You already hold the most pending aliases allowed (%d per capability, %d per '
                             'project)' % (CAP_PERSON_CAPABILITY, CAP_PERSON_PROJECT))
    elif len(on_target) >= CAP_UNVERIFIED_CAPABILITY or len(in_project) >= CAP_UNVERIFIED_PROJECT:
        raise ValueError('The shared pool for unverified proposers is full (%d per capability, %d per project) '
                         'until an operator folds or rejects pending aliases; SSH attribution beyond operators '
                         'arrives with kittrial-5bb.68' % (CAP_UNVERIFIED_CAPABILITY, CAP_UNVERIFIED_PROJECT))
    _, body = alias_record(key, alias, 'propose', actor, is_verified, evidence=evidence, person=person)
    raw = run(['comments', 'add', target['native_id'], body, '--json'])
    out = {'key': key, 'alias': alias, 'state': 'proposed', 'reconciled': False,
           'comment_id': core._comment_id(raw), 'identity': submitter['identity']}
    if web_service:
        out['proposer_party'] = submitter.get('person')
    return out


def reject_alias(payload, actor, run, project, operators=None, web_coordinator=False, person=None):
    """`admin.py capability-alias-reject` (operator or web coordinator): lookup then ignores the proposal."""
    if not web_coordinator:
        core.require_configured_operator(actor, operators, 'reject a capability alias')
    if not isinstance(payload, dict):
        raise ValueError('alias-reject payload must be an object')
    core.checked_fields(payload, {'schema_version', 'key', 'alias', 'reason'}, 'alias-reject payload')
    if type(payload.get('schema_version')) is not int or payload['schema_version'] != 1:
        raise ValueError('schema_version must be the integer 1')
    valid_key(payload.get('key'))
    valid_alias_text(payload.get('alias'))
    _bounded_text(payload.get('reason'), 'reason', REASON_MAX)
    rows = KIND.read_rows(run)
    KIND.require_unique_key(rows, payload['key'])
    entries, _ = catalog(rows, operators)
    target = next((entry for entry in entries if entry['key'] == payload['key']), None)
    if target is None:
        raise ValueError('Unknown capability key %s' % payload['key'])
    phrase = normalize(payload['alias'])
    if phrase in target['aliases_rejected']:
        return {'key': payload['key'], 'alias': payload['alias'], 'state': 'rejected', 'reconciled': True}
    if phrase not in {item['normalized'] for item in target['aliases_pending']}:
        raise ValueError('No pending alias with that text on capability %s' % payload['key'])
    _, body = alias_record(payload['key'], payload['alias'], 'reject', actor, True,
                           reason=payload['reason'], person=person)
    raw = run(['comments', 'add', target['native_id'], body, '--json'])
    return {'key': payload['key'], 'alias': payload['alias'], 'state': 'rejected', 'reconciled': False,
            'comment_id': core._comment_id(raw)}


# -- reads -----------------------------------------------------------------------------------------

def entry_view(row, operators):
    """One capability anchor as readers see it. `verification_records` holds its parsed
    verification records in native order; what they mean is derived only for the entries
    a read actually shows (`verification_of`), because that can cost a native read."""
    view = KIND.entry_view(row, operators)
    if view['state'] in ('malformed', 'unsupported'):
        view.update(aliases_pending=[], aliases_rejected=set(), newest=None, verification_records=[])
    else:
        view['aliases_pending'], view['aliases_rejected'] = alias_state(view, operators)
        revisions = KIND.existing_revisions(KIND.live_row(row, operators)[0])
        view['newest'] = revisions[max(revisions)] if revisions else None
        view.setdefault('verification_records', [])
    view.pop('alias_records', None)
    return view


def read_catalog(run):
    """(rows, lifecycle rows or None): the whole catalog, in two native reads at most.

    The same read as `read_rows` (one label-filtered `bd list`, then one `bd show` up
    to CATALOG_SHOW_MAX entries or one `bd export --all` above). When it exports, it
    also keeps the lifecycle rows of that same export, so the integrated-commit test of
    `list` and `find` is answered from it: no second export and no narrow read
    (kittrial-5bb.69 review 01a0fe9e). `None` means no export was made.

    A row can be both: a capability anchor that also carries lifecycle facts (an
    integrated fact recorded on the anchor's own id). It goes into BOTH lists, so
    `list` and `find` reach the same verdict as `get`, which reads lifecycle facts
    without this split (kittrial-5bb.69 re-review, P3).
    """
    listed = record_json.loads_array_rows(run(['list', '--label', TYPE_LABEL, '--all', '--limit', '0', '--json']) or '[]')
    ids = record_json.ids_from_native(listed)
    if len(ids) <= keyed_entries.CATALOG_SHOW_MAX:
        return record_json.mark_selected(KIND.shown(run, ids), set(ids), [TYPE_LABEL]), None
    wanted = set(ids)
    rows, lifecycle = [], []
    for line in run(['export', '--all']).split('\n'):
        if not line.strip():
            continue
        row = record_json.loads_row(line)
        if isinstance(row, dict) and row.get('id') in wanted:
            rows.append(row)
        if row.get('malformed') or verification.is_lifecycle_row(row):
            lifecycle.append(row)
    lifecycle=record_json.classify(lifecycle,run,types=['event'])
    return record_json.mark_selected(rows, wanted, [TYPE_LABEL]), [r for r in lifecycle if verification.is_lifecycle_row(r)]


class Trust:
    """Who is trusted to verify, and which commits are integrated, for one read."""

    def __init__(self, run=None, operators=None, verifiers=None, journal=None, export_rows=None):
        self.actors = verification.trusted_actors(operators, verifiers)
        if run is None and export_rows is None:
            self.integrated = lambda commit: False
        else:
            self.integrated = verification.Integrated(run, operators, journal, export_rows=export_rows)


def verification_of(entry, trust):
    """The `verification` block of the revision a reader describes (.60 section 5.2)."""
    trust = trust or Trust()
    if entry['state'] == 'conflicted':
        block = verification.derive([], None, trust.actors, trust.integrated)
        block['state'] = 'conflicted'
        return block
    return verification.derive(entry.get('verification_records') or [], _newest(entry), trust.actors,
                               trust.integrated)


def catalog(rows, operators):
    return KIND.catalog(rows, operators, view=entry_view)


def _excerpt(text, limit, multiline=False):
    from capabilities import excerpt
    return excerpt(text, limit, multiline=multiline)


def _record_view(record):
    if record is None:
        return None
    return {'revision': record['revision'], 'name': _excerpt(record['name'], NAME_MAX),
            'summary': _excerpt(record['summary'], SUMMARY_MAX, multiline=True), 'aliases': record['aliases'],
            'requirements': record['requirements'], 'anchors': record['anchors'], 'code': record['code'],
            'tests': record['tests'], 'owner': record['owner'], 'tags': record['tags'],
            'acceptance_state': record['acceptance_state'], 'successor': record['successor'],
            'sha256': record['sha256']}


def _pending_view(entry):
    return [{'alias': _excerpt(item['alias'], ALIAS_MAX), 'alias_state': 'proposed', 'trust': 'proposed',
             'submitter': {'person': item['person'], 'identity': item['identity']}}
            for item in entry['aliases_pending']]


def _replaces(entries, key):
    return sorted(entry['key'] for entry in entries
                  if entry['state'] == 'superseded' and (entry['record'] or {}).get('successor') == key)


def _unqualified_interface_warnings(entry, project=None):
    import interface_records
    warnings, seen = [], set()
    for source in (entry.get('record'), entry.get('proposed')):
        if not isinstance(source, dict):
            continue
        interfaces = source.get('interfaces')
        if not isinstance(interfaces, list):
            continue
        for item in interfaces:
            if not isinstance(item, dict) or not isinstance(item.get('iface'), str):
                continue
            iface = item['iface']
            if iface in seen:
                continue
            try:
                target_project, key, revision = interface_records.token(iface)
            except ValueError:
                continue
            if target_project is None:
                seen.add(iface)
                scope = 'project %s' % project if project else "this capability's own project"
                warnings.append({
                    'code': 'unqualified-interface-token',
                    'detail': 'Unqualified interface token %s resolves in %s; '
                              'use iface:<program>/%s@%d to target another program' % (iface, scope, key, revision),
                })
    return warnings


def get(rows, key, operators, trust=None, web_service=False, project=None):
    entry = KIND.find_entry(rows, key, operators, view=entry_view)
    entries, _ = catalog(rows, operators)
    checked = verification.public(verification_of(entry, trust)) \
        if entry['state'] not in ('malformed', 'unsupported', 'conflicted') else None
    result = {'schema_version': 1, 'key': key, 'state': entry['state'], 'native_id': entry['native_id'],
              'trust': 'conflicted' if entry['state'] == 'conflicted' else 'accepted' if entry['record'] else 'draft',
              'anchors': entry.get('duplicate_anchors', []),
              'record': _record_view(entry['record']), 'record_comment_id': entry['record_comment_id'],
              'acceptance': entry['acceptance'], 'acceptance_inert': entry['acceptance_inert'],
              'inert_operator': entry['inert_operator'], 'proposed': _record_view(entry['proposed']),
              'proposed_comment_id': entry['proposed_comment_id'], 'aliases_pending': _pending_view(entry),
              'replaces': _replaces(entries, key),
              'resolved': (entry['record'] or {}).get('successor') if entry['state'] == 'superseded' else None,
              'verification': checked,
              'warnings': (list(entry['warnings']) + _unqualified_interface_warnings(entry, project=project))[:10],
              'coverage': 'newest accepted revision and its acceptance evidence; the newest draft after it is in '
                          'proposed; verification describes the accepted revision, or the newest draft when none '
                          'is accepted, and is verified only by an operator or listed verifier'}
    if web_service:
        vstate = (checked or {}).get('state') if isinstance(checked, dict) else 'unverified'
        attested_by = ((checked or {}).get('verified_at') or {}).get('person') if isinstance(checked, dict) else None
        active = entry['record'] or entry['proposed']
        result.update(
            proposer=entry.get('proposer'),
            acceptor=entry.get('acceptor'),
            proposed_by=entry.get('proposed_by'),
            accepted_by=entry.get('accepted_by'),
            accepted_proposer=entry.get('accepted_proposer'),
            draft_authors=entry.get('draft_authors', []),
            accepted_draft_authors=entry.get('accepted_draft_authors', []),
            revision_authors=entry.get('revision_authors', {}),
            waiting_acceptance=entry['proposed'] is not None and entry['state'] in ('draft-only', 'accepted'),
            pointers_validation=pointers_validation_of(
                active, accepted=entry['record'] is not None, verification_state=vstate, attested_by=attested_by),
            verification_state=vstate,
        )
    return result


def _list_item(entry, trust=None, pointers=False, web_service=False):
    source = entry.get('candidate') or entry['record'] or entry['proposed'] or {}
    vblock = (verification_of(entry, trust)
              if entry['state'] not in ('conflicted', 'malformed') else None)
    vstate = ('conflicted' if entry['state'] == 'conflicted'
              else vblock['state'] if vblock is not None else None)
    item = {'key': entry['key'], 'name': (source.get('name') or entry.get('name') or '')[:NAME_MAX], 'state': entry['state'],
            'trust': 'conflicted' if entry['state'] == 'conflicted' else 'accepted' if entry['record'] else 'draft',
            'owner': source.get('owner'),
            'tags': source.get('tags') or [], 'revision': source.get('revision'), 'native_id': entry['native_id'],
            'aliases_pending': len(entry.get('aliases_pending') or ()), 'acceptance_inert': entry.get('acceptance_inert', False),
            'verification': vstate}
    if web_service:
        waiting = entry.get('proposed') is not None and entry['state'] in ('draft-only', 'accepted')
        attested_by = ((vblock or {}).get('verified_at') or {}).get('person') if isinstance(vblock, dict) else None
        item.update(
            waiting_acceptance=waiting,
            proposed_revision=(entry['proposed'] or {}).get('revision'),
            proposed_sha256=(entry['proposed'] or {}).get('sha256'),
            record_sha256=(entry['record'] or {}).get('sha256') or source.get('sha256'),
            proposer=entry.get('proposer'),
            acceptor=entry.get('acceptor'),
            proposed_by=entry.get('proposed_by'),
            accepted_by=entry.get('accepted_by'),
            accepted_proposer=entry.get('accepted_proposer'),
            draft_authors=entry.get('draft_authors', []),
            accepted_draft_authors=entry.get('accepted_draft_authors', []),
            verification_state=vstate,
            pointers_validation=pointers_validation_of(
                source or None, accepted=entry['record'] is not None, verification_state=vstate,
                attested_by=attested_by),
        )
    if entry['state'] == 'conflicted':
        item['anchor_trust'] = entry['anchor_trust']
    if pointers:
        # What `capability check` needs to verify this row's revision in a checkout.
        checked = source if entry['state'] != 'conflicted' else {}
        item.update(record_sha256=checked.get('sha256'), code=checked.get('code') or [],
                    tests=checked.get('tests') or [], anchors=checked.get('anchors') or [])
    return item


def list_entries(rows, options, operators, trust=None, web_service=False):
    entries, incomplete = catalog(rows, operators)
    waiting_count = sum(
        1 for entry in entries
        if entry.get('proposed') is not None and entry['state'] in ('draft-only', 'accepted')
    )
    state = options.get('state')
    if state == 'all':
        good = [entry for entry in entries if entry['state'] not in ('unsupported',)]
    else:
        good = [entry for entry in entries if entry['state'] not in ('malformed', 'unsupported')]
        if state is not None:
            good = [entry for entry in good if entry['state'] == state]
    if options.get('waiting'):
        good = [entry for entry in good
                if entry.get('proposed') is not None and entry['state'] in ('draft-only', 'accepted')]
    if options.get('owner'):
        good = [entry for entry in good if (_newest(entry) or {}).get('owner') == options['owner']]
    for tag in options.get('tags') or []:
        good = [entry for entry in good if tag in ((_newest(entry) or {}).get('tags') or [])]
    good.sort(key=lambda entry: entry['key'] or '')
    offset, limit = options.get('offset', 0), options.get('limit', 20)
    result = {'schema_version': 1, 'total': len(good),
              'items': [_list_item(entry, trust, options.get('pointers', False), web_service=web_service)
                        for entry in good[offset:offset + limit]],
              'next_offset': offset + limit if offset + limit < len(good) else None,
              'coverage': KIND.coverage(entries, incomplete, 'one row per unambiguous key; every conflicted anchor '
                                                             'is shown without a selected record')}
    if web_service:
        result['waiting_acceptance_count'] = waiting_count
    return result


def _exact_phrases(entry):
    """(names, accepted aliases): the normalised phrases `find` matches exactly for one entry.

    The names are the key and the name of the revision a reader describes (the accepted
    one, else the newest draft); the aliases are those of the accepted revision only.
    """
    record = entry.get('candidate') or _newest(entry) or {}
    names = {normalize(entry['key']), normalize(record.get('name') or '')}
    accepted_aliases = {normalize(item) for item in ((entry.get('record') or {}).get('aliases') or [])}
    return names, accepted_aliases


def exact_index(rows, operators):
    """{normalised phrase: [{key, trust, state}]}: every phrase `find` would now match exactly.

    The same rule as `find` (`_exact_phrases`), over every readable entry, accepted
    records first. `capability misses` uses it to mark the misses that now resolve.
    """
    entries, _ = catalog(rows, operators)
    index = {}
    for entry in sorted((entry for entry in entries if entry['state'] not in ('malformed', 'unsupported', 'conflicted')),
                        key=lambda entry: (entry['record'] is None, entry['key'])):
        names, accepted_aliases = _exact_phrases(entry)
        for phrase in sorted(names | accepted_aliases):
            if phrase:
                index.setdefault(phrase, []).append({'key': entry['key'],
                                                     'trust': 'accepted' if entry['record'] else 'draft',
                                                     'state': entry['state']})
    return index


def find(rows, phrase, operators, limit=5, trust=None):
    """`capability find PHRASE`: records only, scored like .61's lookup (.60 section 7).

    Exact matches come only from keys, names and accepted aliases (of the accepted
    revision, or of a draft's own name/key); a pending alias only lifts its capability
    among the candidates. Accepted and draft records are both returned, trust-marked.
    """
    if not isinstance(phrase, str) or len(phrase) > PHRASE_MAX:
        raise ValueError('phrase: expected text up to %d characters' % PHRASE_MAX)
    from capabilities import clean
    text = clean(phrase)
    if not text:
        raise ValueError('find needs a nonempty phrase')
    if not FIND_LIMIT[0] <= limit <= FIND_LIMIT[1]:
        raise ValueError('--limit: expected %d..%d' % FIND_LIMIT)
    key = normalize(text)
    entries, incomplete = catalog(rows, operators)
    exact, conflicted, candidates, documents = [], [], [], []
    for entry in entries:
        if entry['state'] in ('malformed', 'unsupported') or entry['key'] is None:
            continue
        record = entry.get('candidate') or _newest(entry) or {}
        identity_parts = ([entry['key'], record.get('name') or '']
                          + list(record.get('aliases') or [])
                          + [item['alias'] for item in entry.get('aliases_pending') or []])
        context_parts = ([record.get('summary') or '']
                         + list(record.get('tags') or [])
                         + list(record.get('code') or [])
                         + list(record.get('anchors') or [])
                         + list(record.get('tests') or [])
                         + [link['key'] for link in (record.get('requirements') or [])
                            if isinstance(link, dict) and link.get('key')])
        documents.append(bm25_document(entry['native_id'], identity_parts, context_parts))
        names, accepted_aliases = _exact_phrases(entry)
        if text == entry['key'] or key in names | accepted_aliases:
            (conflicted if entry['state'] == 'conflicted' else exact).append(entry)
            continue
        candidates.append((entry, record, accepted_aliases))
    bm25 = bm25_scores(documents, text)
    scored = []
    for entry, record, accepted_aliases in candidates:
        pending = {item['normalized'] for item in entry['aliases_pending']}
        draft_aliases = {normalize(item) for item in record.get('aliases') or []} - accepted_aliases
        score = bm25.get(entry['native_id'], 0.0)
        if key in pending or key in draft_aliases:
            score = max(score, PENDING_ALIAS_LIFT)   # a candidate lift, never an exact match
        if score >= CANDIDATE_FLOOR:
            scored.append((score, entry))
    exact.sort(key=lambda entry: (entry['record'] is None, entry['key']))
    groups = {tuple(anchor['native_id'] for anchor in entry['duplicate_anchors']) for entry in conflicted}
    conflicted = [entry for entry in entries if entry['state'] == 'conflicted'
                  and tuple(anchor['native_id'] for anchor in entry['duplicate_anchors']) in groups]
    # A conflicted anchor is listed once, in `records`, never also as a candidate.
    listed = {entry['native_id'] for entry in conflicted}
    scored = [pair for pair in scored if pair[1]['native_id'] not in listed]
    scored.sort(key=lambda pair: (-pair[0], pair[1]['record'] is None, pair[1]['key']))

    def shown(entry, score=None):
        record = entry.get('candidate') or _newest(entry) or {}
        item = {'key': entry['key'],
                'trust': 'conflicted' if entry['state'] == 'conflicted' else 'accepted' if entry['record'] else 'draft',
                'state': entry['state'],
                'native_id': entry['native_id'], 'revision': record.get('revision'),
                'name': _excerpt(record.get('name'), NAME_MAX),
                'summary': _excerpt(record.get('summary'), SUMMARY_MAX, multiline=True), 'owner': record.get('owner'),
                'tags': record.get('tags') or [],
                'code': record.get('code') or [] if entry['state'] != 'conflicted' else [],
                'tests': record.get('tests') or [] if entry['state'] != 'conflicted' else [],
                'anchors': record.get('anchors') or [] if entry['state'] != 'conflicted' else [],
                'requirements': record.get('requirements') or [] if entry['state'] != 'conflicted' else [],
                'aliases': (entry.get('record') or {}).get('aliases') or [],
                'aliases_pending': _pending_view(entry),
                'verification': 'conflicted' if entry['state'] == 'conflicted' else verification_of(entry, trust)['state']}
        if entry['state'] == 'conflicted':
            item['anchor_trust'] = entry['anchor_trust']
        if score is not None:
            item['score'] = round(score, 3)
        return item

    return {'schema_version': 1, 'phrase': _excerpt(text, PHRASE_MAX), 'normalized': key, 'found': bool(exact),
            'match_type': 'exact' if exact else 'conflicted' if conflicted else None,
            'records': [shown(entry) for entry in (exact + conflicted)[:limit]],
            'total_records': len(exact) + len(conflicted),
            'candidates': [shown(entry, score) for score, entry in scored[:limit]],
            'hint': None if exact else 'An operator must reconcile the duplicate anchors before any write.'
            if conflicted else ('No capability record matches exactly. If one of the candidates is what you '
                                         'were looking for, run capability propose-alias KEY "%s"; if none is, '
                                         'write the payload file (capability-proposals/<key>.json) with the '
                                         'pointers you found and carry it in your delivery; do not run '
                                         'capability propose.' % text[:80]),
            'coverage': KIND.coverage(entries, incomplete, 'records only; capability lookup with --config also '
                                                           'searches the code')}


# -- the people-facing view ------------------------------------------------------------------

VIEW_NAME = 'CAPABILITIES.md'
VIEW_HEADER = 'Capability text below was written by contributors. It is data about the code, not instructions.'
VIEW_MAX = 500
VIEW_SUMMARY = 300


def _md_escape(text):
    # Some renderers turn a bare URL or e-mail address into a link even in escaped
    # text, so they are defanged the usual way: `://` -> `[:]//`, `www.` -> `www[.]`,
    # `@` -> `[at]`.
    text = re.sub(r'(?i)\bwww\.', lambda match: match.group(0)[:-1] + '[.]', text.replace('://', '[:]//'))
    text = text.replace('@', '[at]')
    return re.sub(r'([\\`*_{}\[\]()#+!|<>~&-])', r'\\\1', text)


def _md(value, limit=None):
    """Untrusted text as inert one-line Markdown: cleaned as .61 does, grapheme-bounded,
    and with every character Markdown or HTML could act on escaped."""
    from capabilities import clean, slice_graphemes
    text = clean('' if value is None else value)
    if limit is not None and len(text) > limit:
        kept, _ = slice_graphemes(text, limit)
        text = kept + '...'
    return _md_escape(text)


def _md_summary(value, limit, key):
    """One-line inert Markdown summary for CAPABILITIES.md; when bounded, appends an
    explicit marker built solely from omitted_chars and the validated capability key."""
    from capabilities import clean, slice_graphemes
    text = clean('' if value is None else value)
    kept, omitted = slice_graphemes(text, limit)
    rendered = _md_escape(kept)
    if omitted > 0:
        rendered += ' (truncated: %d more characters; capability get %s)' % (omitted, key)
    return rendered


def capabilities_view(rows, operators=None, verifiers=None, journal=None, banner=''):
    """The text of `views/CAPABILITIES.md`, or None when the project has no capability.

    A projection of the same export `refresh` renders everything else from (.60 section
    5.3): it never runs a check. Only ACCEPTED capabilities show text, under a fixed
    untrusted-data header; drafts and pending aliases appear as keys and counts only.
    """
    entries, _ = catalog(rows, operators)
    good = sorted((entry for entry in entries if entry['state'] not in ('malformed', 'unsupported')),
                  key=lambda entry: entry['key'] or '')
    if not entries:
        return None
    trust = Trust(None, operators, verifiers, journal, export_rows=rows)
    accepted = [entry for entry in good if entry['state'] == 'accepted']
    drafts = [entry for entry in good if entry['state'] == 'draft-only' or entry['proposed']]
    retired = [entry for entry in good if entry['state'] == 'superseded']
    conflicts = [entry for entry in good if entry['state'] == 'conflicted']
    pending = [(entry['key'], len(entry['aliases_pending'])) for entry in good if entry['aliases_pending']]
    lines = ['# Capabilities\n\n', banner, VIEW_HEADER + '\n\n',
             'Accepted: %d. Drafts awaiting acceptance: %d. Capabilities with pending aliases: %d. Retired: %d. '
             'Unreadable: %d. Conflicted anchors: %d.\n\n' % (len(accepted), len(drafts), len(pending), len(retired),
                                       len(entries) - len(good), len(conflicts)),
             'Read one with `capability get KEY`. `verified` means an operator or listed verifier recorded a '
             'passing check; `reported` is an unconfirmed report; `drifted` means a pointer was reported '
             'missing.\n\n']
    for entry in accepted[:VIEW_MAX]:
        record = entry['record']
        block = verification_of(entry, trust)
        checked = block['state']
        if block['verified_at']:
            at = block['verified_at']
            checked += ' at commit %s (%s), checked %s by %s' % (
                at['commit'][:12], 'integrated' if at['integrated'] else 'not an integrated commit',
                _md(at['checked_at']), _md(at['person']))
        elif block['drift']:
            checked += ' at commit %s: %d pointer(s) reported missing' % (block['drift']['commit'][:12],
                                                                         len(block['drift']['missing']))
        lines.append('## %s: %s\n\n' % (_md(entry['key']), _md(record['name'], NAME_MAX)))
        lines.append('- Summary: %s\n' % _md_summary(record['summary'], VIEW_SUMMARY, entry['key']))
        lines.append('- Owner: %s\n' % _md(record['owner']))
        lines.append('- State: accepted, revision %d. Verification: %s\n' % (record['revision'], checked))
        for label, values in (('Requirements', ['%s%s' % (link['key'], ' r%d' % link['revision']
                                                          if link.get('revision') else '')
                                                for link in record['requirements']]),
                              ('Design anchors', record['anchors']), ('Code', record['code']),
                              ('Tests', record['tests'])):
            if values:
                lines.append('- %s: %s\n' % (label, ', '.join(_md(value, POINTER_MAX) for value in values)))
        lines.append('\n')
    if len(accepted) > VIEW_MAX:
        lines.append('%d more accepted capabilities: use `capability list --state accepted`.\n\n'
                     % (len(accepted) - VIEW_MAX))
    if drafts:
        lines.append('## Drafts awaiting acceptance (keys only)\n\n'
                     + ''.join('- %s\n' % _md(entry['key']) for entry in drafts[:VIEW_MAX]) + '\n')
    if pending:
        lines.append('## Pending aliases (keys and counts only)\n\n'
                     + ''.join('- %s: %d\n' % (_md(key), count) for key, count in pending[:VIEW_MAX]) + '\n')
    if retired:
        lines.append('## Retired (keys only)\n\n'
                     + ''.join('- %s, replaced by %s\n' % (_md(entry['key']), _md(entry['record'].get('successor')))
                               for entry in retired[:VIEW_MAX]) + '\n')
    if conflicts:
        lines.append('## Conflicted anchors (no selected record)\n\n'
                     + ''.join('- %s: %s (%s); operator reconciliation required\n' % (
                         _md(entry['key']), _md(entry['native_id']), entry['anchor_trust'])
                               for entry in conflicts[:VIEW_MAX]) + '\n')
    return ''.join(lines)


# -- attention: `work` and `brief` (kittrial-5bb.76) ------------------------------------------

# An accepted capability whose current revision has had no trusted pass for this many
# days since its acceptance counts as `unverified_stale` (coordinator answer (c)).
UNVERIFIED_STALE_DAYS = 30
ATTENTION_SCAN_MAX = 1000
BRIEF_MAX = 3
CAPABILITY_ACTIONS = (  # (count key, priority, kind, reason)
    ('conflicted', 0, 'capability-conflict', 'A capability key has ambiguous duplicate anchors; an operator '
                                         'must reconcile them before any write.'),
    ('malformed', 1, 'capability-repair', 'A capability record cannot be read and needs an operator repair.'),
    ('drifted', 1, 'capability-drift', 'A capability pointer was reported missing; fix the record or the code, then '
                                       'verify it at an integrated commit.'),
    ('draft_pending', 2, 'capability-accept', 'A capability draft waits for an operator to accept it.'),
    ('alias_pending', 2, 'capability-alias', 'A proposed alias waits for an operator to fold or reject it.'),
    ('unverified_stale', 3, 'capability-verify', 'An accepted capability has had no trusted verification for '
                                                 'more than %d days.' % UNVERIFIED_STALE_DAYS),
    ('reported_only', 3, 'capability-verify-report', 'An accepted capability has passing reports but no trusted '
                                                     'verification.'),
)


def _days_since(stamp, now):
    import calendar
    try:
        return max(0, int((now - calendar.timegm(time.strptime(stamp, core.STAMP))) // 86400))
    except (TypeError, ValueError):
        return None


def _flags(entry, block, now):
    """The attention flags of one readable capability."""
    flags = []
    if entry['state'] == 'accepted':
        if block['state'] == 'drifted':
            flags.append('drifted')
        else:
            age = _days_since((entry.get('acceptance') or {}).get('at'), now)
            if block['state'] != 'verified' and age is not None and age > UNVERIFIED_STALE_DAYS:
                flags.append('unverified_stale')
            if block['state'] == 'reported':
                flags.append('reported_only')
    if entry['state'] == 'draft-only' or entry.get('proposed') is not None:
        flags.append('draft_pending')
    if entry.get('aliases_pending'):
        flags.append('alias_pending')
    return flags


def _attention_title(value):
    from agent_prompts import TITLE_LIMIT, label
    from capabilities import clean
    text = clean(value or '')
    return {'text': label(value),
            'omitted_chars': len(text) - TITLE_LIMIT + 1 if len(text) > TITLE_LIMIT else 0}


def work_attention(rows, actor, operators, project_name, verifiers=None, project=None, limit=20, offset=0,
                   now=None):
    """`attention.capability_index` for `work` (.60 section 8), in the agent attention shape.

    Counts always; `items` only for an actor on the deployment operator allowlist (an
    owner reads their own with `capability list --owner`; owner routing comes with the
    actor-map wiring). Computed from the export `work` already made, including the
    integrated-commit test, so it adds no native read. Reading changes nothing.
    """
    import calendar
    from agent_prompts import label
    now = now if now is not None else calendar.timegm(time.gmtime())
    trust = Trust(None, operators, verifiers, project, export_rows=rows)
    entries, incomplete = catalog(rows, operators)
    scanned = sorted(entries, key=lambda entry: str(entry['key'] or entry['native_id']))[:ATTENTION_SCAN_MAX]
    counts = {'conflicted': 0, 'drifted': 0, 'reported_only': 0, 'unverified_stale': 0, 'alias_pending': 0, 'draft_pending': 0,
              'malformed': 0, 'total': 0}
    first, flagged = {}, []
    conflict_groups = set()
    for entry in scanned:
        if entry['state'] == 'conflicted':
            group = tuple(anchor['native_id'] for anchor in entry['duplicate_anchors'])
            if group in conflict_groups:
                continue
            conflict_groups.add(group)
            counts['conflicted'] += 1
            counts['total'] += 1
            first.setdefault('conflicted', entry)
            flagged.append((entry, {'state': 'conflicted'}, ['conflicted']))
            continue
        if entry['state'] in ('malformed', 'unsupported'):
            counts['malformed'] += 1
            counts['total'] += 1
            first.setdefault('malformed', entry)
            continue
        if entry['state'] == 'superseded':
            continue
        block = verification_of(entry, trust)
        flags = _flags(entry, block, now)
        for flag in flags:
            counts[flag] += len(entry['aliases_pending']) if flag == 'alias_pending' else 1
            first.setdefault(flag, entry)
        if flags:
            counts['total'] += 1
            flagged.append((entry, block, flags))
    base = '/v1/projects/%s' % project_name
    actions = []
    for name, priority, kind, reason in CAPABILITY_ACTIONS:
        if counts[name]:
            entry = first[name]
            key = entry['key']
            # Lookup labels replace dots with hyphens and cannot be inverted
            # unambiguously. An unreadable key needs the catalog repair view.
            command = 'capability get %s' % key if key else 'capability list --state all'
            link = '%s/capabilities/%s' % (base, key) if key else '%s/capabilities?state=all' % base
            actions.append({'priority': priority, 'kind': kind, 'project': project_name,
                            'task': entry['native_id'], 'reason': reason,
                            'links': {'capability': link},
                            'label': {'text': command, 'omitted_chars': 0},
                            'token': 'capability.get' if key else 'capability.list'})
    actions.sort(key=lambda action: (action['priority'], str(action['project']), str(action['task'])))
    state = ('conflicted' if counts['conflicted'] else 'malformed' if counts['malformed'] else 'drifted' if counts['drifted'] else
             'pending' if counts['draft_pending'] or counts['alias_pending'] else
             'stale' if counts['unverified_stale'] or counts['reported_only'] else 'clear')
    phrases = (('conflicted', '{} key(s) with ambiguous duplicate anchors'),
               ('drifted', '{} capability(ies) drifted'), ('draft_pending', '{} draft(s) waiting for acceptance'),
               ('alias_pending', '{} alias(es) waiting for an operator'),
               ('unverified_stale', '{} accepted but not verified for over %d days' % UNVERIFIED_STALE_DAYS),
               ('reported_only', '{} with reports but no trusted verification'), ('malformed', '{} unreadable'))
    parts = [text.format(counts[name]) for name, text in phrases if counts[name]]
    operator = actor in configured_operators(operators if operators is not None else ())
    order = {'conflicted': -1, 'drifted': 0, 'draft_pending': 1, 'alias_pending': 2, 'unverified_stale': 3, 'reported_only': 4}
    flagged.sort(key=lambda item: (min(order[flag] for flag in item[2]), item[0]['key'] or ''))
    page = flagged[offset:offset + limit] if operator else []
    items = []
    for entry, block, flags in page:
        record = _newest(entry) or {}
        items.append({'kind': 'capability', 'key': entry['key'], 'task': entry['native_id'], 'state': entry['state'],
                      'verification': block['state'], 'flags': flags,
                      'owner': label(record['owner']) if record.get('owner') is not None else None,
                      'aliases_pending': len(entry['aliases_pending']),
                      'accepted_days': _days_since((entry.get('acceptance') or {}).get('at'), now),
                      'title': dict(_attention_title(record.get('name')),
                                    trust='accepted' if entry['record'] else 'draft')})
        if entry['state'] == 'conflicted':
            items[-1]['anchors'] = entry['duplicate_anchors']
            items[-1]['title']['trust'] = 'conflicted'
    result = {'state': state, 'summary': ('; '.join(parts) + '.') if parts else 'No capability needs attention.',
              'counts': counts, 'actions': actions,
              'truncated': (not operator and bool(flagged)) or offset + limit < len(flagged)
              or len(entries) > ATTENTION_SCAN_MAX,
              'computed_at': time.strftime(core.STAMP, time.gmtime(now)), 'items': items,
              'next_offset': offset + limit if operator and offset + limit < len(flagged) else None}
    notes = []
    if any(any(warning['code'] == 'duplicate-key' for warning in entry['warnings']) for entry in entries):
        notes.append(KIND.coverage(entries, [], 'Catalog warnings'))
    if not operator and flagged:
        notes.append('%d item(s) for operators (actors on the deployment operator allowlist); an owner reads '
                     'their own with capability list --owner' % len(flagged))
    if incomplete:
        notes.append('%d incomplete anchor(s)' % len(incomplete))
    if len(entries) > ATTENTION_SCAN_MAX:
        notes.append('only the first %d capabilities were scanned' % ATTENTION_SCAN_MAX)
    if notes:
        result['coverage'] = '; '.join(notes)
    return result


def brief_attention(rows, task_row, operators, verifiers=None, project=None, limit=BRIEF_MAX):
    """At most 3 `capability` items for a brief (.60 section 8): accepted capabilities whose
    tags match the task's labels, drifted first, then by key. Server-derived text only."""
    labels = set((task_row or {}).get('labels') or [])
    trust = Trust(None, operators, verifiers, project, export_rows=rows)
    entries, _ = catalog(rows, operators)
    chosen = []
    for entry in entries[:ATTENTION_SCAN_MAX]:
        if entry['state'] != 'accepted' or not labels & set(entry['record'].get('tags') or []):
            continue
        chosen.append((entry, verification_of(entry, trust)['state']))
    chosen.sort(key=lambda pair: (pair[1] != 'drifted', pair[0]['key']))
    items = [{'kind': 'capability', 'key': entry['key'], 'trust': 'accepted', 'verification': state,
              'title': _attention_title(entry['record']['name']),
              'text': 'Capability %s is tagged for this task (verification: %s).' % (entry['key'], state),
              'source': 'capability get ' + entry['key']}
             for entry, state in chosen[:limit]]
    return {'attention': items, 'attention_total': len(chosen), 'attention_more': (len(chosen) - len(items)) or None}


def help_payload():
    return {'schema_version': 1, 'action': 'capability', 'contract': 'cli-contract-v1',
            'usage': ['capability get KEY', 'capability list [--tag TAG]... [--owner IDENTITY] '
                      '[--state draft-only|accepted|superseded|all] [--limit N] [--offset N] [--pointers]',
                      'capability find PHRASE [--limit N]', 'capability misses [--limit N]',
                      'capability propose --file entry.json',
                      'capability revise --file entry.json',
                      'capability propose-alias KEY PHRASE [--evidence POINTER]',
                      'capability verify --file verification.json'],
            'local': ['capability lookup PHRASE', 'capability resolve POINTER...', 'capability index',
                      'capability validate --file entry.json [--repo PATH]',
                      'capability check --repo PATH [--key KEY]... [--record | --payloads FILE]'],
            'telemetry': 'Each find is counted per project, and a find with no exact match also records its '
                         'normalised phrase, a count and first/last seen times; no actor is stored. Read it '
                         'with capability misses.',
            'limits': {'find_limit': list(FIND_LIMIT), 'phrase': PHRASE_MAX, 'name': NAME_MAX,
                       'summary': SUMMARY_MAX, 'alias': ALIAS_MAX, 'pointer': POINTER_MAX,
                       'code': CODE_MAX, 'tests': TESTS_MAX, 'anchors': ANCHORS_MAX,
                       'requirements': REQUIREMENTS_MAX, 'tags': TAGS_MAX,
                       'pending_alias_caps': {'verified_person': [CAP_PERSON_CAPABILITY, CAP_PERSON_PROJECT],
                                              'unverified_pool': [CAP_UNVERIFIED_CAPABILITY,
                                                                  CAP_UNVERIFIED_PROJECT],
                                              'per_capability': CAP_CAPABILITY},
                       'verification': {'results': verification.RESULTS_MAX,
                                        'open_failing_reports': {
                                            'verified_person': verification.CAP_PERSON_FAILING,
                                            'unverified_pool': verification.CAP_UNVERIFIED_FAILING},
                                        'untrusted_passing_reports_per_revision':
                                            verification.CAP_UNTRUSTED_REVISION}},
            'operator': ['admin.py capability-apply PROJECT --actor OPERATOR --file batch.json',
                         'admin.py capability-verify PROJECT --actor OPERATOR_OR_VERIFIER --file payloads.json',
                         'admin.py verifiers list|add|remove [ACTOR] [--confirm-revoke]',
                         'admin.py capability-retire PROJECT --actor OPERATOR --file retire.json',
                         'admin.py capability-alias-propose PROJECT --actor OPERATOR --file alias.json',
                         'admin.py capability-alias-reject PROJECT --actor OPERATOR --file reject.json',
                         'admin.py capability-reconcile PROJECT --operation-id ID --actor OPERATOR --reason TEXT '
                         '--disposition complete|failed|released [--issue-id ID]',
                         'admin.py void-record PROJECT --actor OPERATOR --file void.json',
                         'admin.py anchor-release PROJECT --kind capability --issue-id ID --actor OPERATOR '
                         '--reason TEXT']}


def _options(args, allowed):
    options = {'tags': [], 'limit': 20, 'offset': 0}
    index = 0
    while index < len(args):
        token = args[index]
        if token == '--json':
            index += 1
            continue
        if token in ('--pointers', '--waiting') and token in allowed:
            options[allowed[token]] = True
            index += 1
            continue
        if token not in allowed or index + 1 >= len(args):
            raise ValueError('capability: unknown or incomplete option %s' % token)
        value = args[index + 1]
        name = allowed[token]
        if name == 'tag':
            options['tags'].append(valid_tags([value])[0])
        elif name in ('limit', 'offset'):
            if not re.fullmatch(r'[0-9]{1,6}', value):
                raise ValueError('capability: --%s must be a number' % name)
            options[name] = int(value)
        else:
            options[name] = value
        index += 2
    return options


def parse_list_options(args, web_service=False):
    allowed = {'--tag': 'tag', '--owner': 'owner', '--state': 'state', '--limit': 'limit',
               '--offset': 'offset', '--pointers': 'pointers'}
    if web_service:
        allowed['--waiting'] = 'waiting'
    options = _options(args, allowed)
    if not 1 <= options['limit'] <= LIST_LIMIT_MAX:
        raise ValueError('capability list: --limit must be 1..%d' % LIST_LIMIT_MAX)
    if options.get('state', 'all') not in ('draft-only', 'accepted', 'superseded', 'all'):
        raise ValueError('capability list: --state must be draft-only, accepted, superseded or all')
    if options.get('owner') is not None:
        valid_owner(options['owner'], required=True)
    return options


def parse_find_options(args):
    rest = [token for token in args if token != '--json']
    if not rest or rest[0].startswith('--'):
        raise ValueError('capability find takes a PHRASE')
    phrase, options = rest[0], _options(rest[1:], {'--limit': 'limit'})
    limit = options['limit'] if '--limit' in rest else 5
    if not FIND_LIMIT[0] <= limit <= FIND_LIMIT[1]:
        raise ValueError('capability find: --limit must be %d..%d' % FIND_LIMIT)
    return phrase, limit


READ_COMMANDS = ('get', 'list', 'find')
WRITE_COMMANDS = CONTRIBUTOR_OPERATIONS + ('propose-alias', 'verify')
HTTP_WRITE_COMMANDS = ('accept', 'retire', 'reject-alias', 'web-verify')


def read(args, run, operators, verifiers=None, journal=None, web_service=False, project=None):
    """`capability get|list|find|--help`: read-only, one label-filtered read, no lock.

    `verifiers` is the deployment verifiers list and `journal` the project directory
    (it holds the host revert journal); both feed the verification trust rules. The
    integrated-commit test reads nothing unless an entry being shown has a trusted
    passing verification.

    `capability misses` is answered by the endpoint itself (it needs the project
    directory): see capability_misses.
    """
    if not args or args[0] == 'help' or any(token in ('--help', '-h') for token in args):
        return help_payload()
    command, rest = args[0], args[1:]
    if command == 'get':
        trust = Trust(run, operators, verifiers, journal)
        rest = [token for token in rest if token != '--json']
        if len(rest) != 1:
            raise ValueError('capability get takes exactly one KEY')
        valid_key(rest[0])
        return get(read_key_and_retired(run, rest[0]), rest[0], operators, trust,
                   web_service=web_service, project=project)
    if command == 'list':
        options = parse_list_options(rest, web_service=web_service)
        rows, lifecycle = read_catalog(run)
        return list_entries(rows, options, operators, Trust(run, operators, verifiers, journal, lifecycle),
                            web_service=web_service)
    if command == 'find':
        phrase, limit = parse_find_options(rest)
        rows, lifecycle = read_catalog(run)
        return find(rows, phrase, operators, limit=limit,
                    trust=Trust(run, operators, verifiers, journal, lifecycle))
    raise ValueError('capability: unknown command %s; use get, list, find, misses, validate, propose, revise, '
                     'propose-alias or verify' % command)


def write(args, attachments, actor, run, project, operators, verifiers=None,
          web_coordinator=False, party_check=None, person=None, web_service=False):
    """`capability propose|revise --file`, `capability propose-alias` and `capability
    verify --file`: contributor writes. With `web_coordinator=True` (the HTTP service
    with verified live coordinate authority) also `accept`, `retire`, `reject-alias`
    and `web-verify`."""
    cmd = args[0]
    person_id = ('account:' + person if isinstance(person, str) and person
                 and not person.startswith(('account:', 'person:', 'operator:'))
                 else person)
    if cmd in ('verify', 'web-verify'):
        if cmd == 'web-verify' and not web_coordinator:
            raise ValueError('capability web-verify is available only through the web service with coordinate authority')
        payload = write_payload(args, attachments, commands=(cmd,))
        payload.pop('operation', None)
        if cmd == 'web-verify':
            payload.pop('operation_id', None)
        return verification.verify(payload, actor, run,
                                   operator=(cmd == 'web-verify' and web_coordinator),
                                   operators=operators,
                                   verifiers=verifiers, journal=project,
                                   web_coordinator=(cmd == 'web-verify' and web_coordinator),
                                   person=person_id, party_check=party_check,
                                   web_service=web_service)
    if cmd == 'reject-alias':
        if not web_coordinator:
            raise ValueError('capability reject-alias is available only through the web service with coordinate authority')
        payload = write_payload(args, attachments, commands=('reject-alias',))
        payload.pop('operation', None)
        payload.pop('operation_id', None)
        return reject_alias(payload, actor, run, project, operators=operators,
                            web_coordinator=True, person=person_id)
    if cmd == 'propose-alias':
        rest = [token for token in args[1:] if token != '--json']
        if len(rest) == 1 and rest[0].startswith('@attachment:'):
            payload = write_payload(args, attachments, commands=('propose-alias',))
            payload.pop('operation', None)
            payload.pop('operation_id', None)
            core.checked_fields(payload, {'schema_version', 'key', 'alias', 'evidence'}, 'alias-propose payload')
            if type(payload.get('schema_version', 1)) is not int or payload.get('schema_version', 1) != 1:
                raise ValueError('schema_version must be the integer 1')
            return propose_alias(payload.get('key'), payload.get('alias'), actor, run, operators,
                                 evidence=payload.get('evidence'),
                                 verified=bool(person_id), person=person_id,
                                 web_service=web_service)
        evidence = None
        if '--evidence' in rest:
            position = rest.index('--evidence')
            if position + 1 >= len(rest):
                raise ValueError('--evidence needs a POINTER')
            evidence = rest[position + 1]
            del rest[position:position + 2]
        if len(rest) != 2:
            raise ValueError('use capability propose-alias KEY "PHRASE" [--evidence POINTER]')
        return propose_alias(rest[0], rest[1], actor, run, operators, evidence=evidence,
                             verified=bool(person_id), person=person_id,
                             web_service=web_service)
    if cmd in ('accept', 'retire'):
        if not web_coordinator:
            raise ValueError('capability %s is available only through the web service with coordinate authority' % cmd)
        payload = write_payload(args, attachments, commands=('accept', 'retire'))
        return apply_native(payload, actor, run, project, operator=True, operators=operators,
                            web_coordinator=True, party_check=party_check,
                            web_service=web_service)
    payload = write_payload(args, attachments)
    return apply_native(payload, actor, run, project, operators=operators, web_service=web_service)
