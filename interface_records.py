"""Program interface-v1 register (PROGRAM_DESIGN §4, slice 3a).

Slice 3b derives compatibility only from current exact-pin trusted evidence.
Unproved contexts stay compatibility-unverified. Reads never fetch schemas or URLs.
"""
import contextvars
import json
import re
import stat
import time
from datetime import date, datetime, timezone
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import keyed_entries
import interface_verification
import keyed_records as core
import reference_records as refs
from export_requirements import parse_json
from requirements import canonical_bytes, content_hash

ENTRY_PREFIX = 'Kind: interface-entry-v1\n'
ACCEPTANCE_PREFIX = 'Kind: interface-acceptance-v1\n'
KEY = re.compile(r'iface\.([a-z][a-z0-9]*(?:[.-][a-z0-9]+)*)\.v([1-9][0-9]{0,5})\Z')
TOKEN_VALUE = re.compile(r'(iface\.[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*\.v[1-9][0-9]{0,5})@([1-9][0-9]{0,8})\Z')
STATES = ('draft', 'accepted', 'deprecated', 'retired')
CONTENT_FIELDS = ('key', 'name', 'meaning', 'owner_project', 'owner', 'schema', 'compatibility',
                  'replaces', 'state', 'review_by', 'tags')
REVISION_FIELDS = CONTENT_FIELDS + ('decision_record',)
ENTRY_FIELDS = ('schema_version', 'revision', *CONTENT_FIELDS, 'acceptance_state', 'successor', 'sha256')
OPTIONAL_ENTRY_FIELDS = ('attribution', 'decision_record')
BREAKING_CHANGE = 'breaking-by-decision'
ATTRIBUTION_PATTERN = re.compile(
    r'written by host operator ([A-Za-z0-9][A-Za-z0-9_.@/-]{0,160}) on behalf of area ([A-Za-z0-9][A-Za-z0-9_.-]{0,160})\Z'
)
MAX_INTERFACES = 32
PAGE_MAX = 50
AREA_MAX = 50
_CONTEXT = contextvars.ContextVar('interface_context', default=None)
_RECONCILE_EXCLUDED_IDS = contextvars.ContextVar('interface_reconcile_excluded_ids', default=None)


class Refusal(ValueError):
    status = 409


class DraftRefusal(Refusal):
    status = 403


@contextmanager
def context(value):
    token = _CONTEXT.set(value)
    try:
        yield
    finally:
        _CONTEXT.reset(token)

def require_breaking_writes(record, ctx=None):
    if record['compatibility']['change'] == BREAKING_CHANGE:
        ctx = ctx if ctx is not None else _CONTEXT.get()
        if ctx is None or ctx.breaking_writes is not True:
            raise Refusal('interface_breaking_writes is off. A deployment operator must enable breaking-by-decision writes.')


def valid_key(value, where='key'):
    if not isinstance(value, str) or len(value) > 80 or not KEY.fullmatch(value):
        raise ValueError(where + ' must be iface.<name>.v<positive-major>, at most 80 characters')
    return value


def token(value, here=None):
    if not isinstance(value, str) or not value.startswith('iface:') or len(value) > 200:
        raise ValueError('iface must be a pinned iface:<project>/<key>@<revision> token')
    local = value[6:]
    project = here
    if '/' in local:
        project, local = local.split('/', 1)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}', project):
            raise ValueError('Invalid interface project')
    match = TOKEN_VALUE.fullmatch(local)
    if not match:
        raise ValueError('iface must name an interface key and a positive pinned @revision')
    valid_key(match[1])
    return project, match[1], int(match[2])


def valid_interfaces(value, here=None):
    if not isinstance(value, list) or len(value) > MAX_INTERFACES:
        raise ValueError('interfaces must be a list of at most 32 entries')
    seen = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {'iface', 'role'}:
            raise ValueError('Each interface link is exactly {iface, role}')
        token(item['iface'])
        if item['role'] not in ('provides', 'consumes'):
            raise ValueError('Interface role must be provides or consumes')
        # A capability cannot claim two minima or opposite roles for the same major.
        project, key, _ = token(item['iface'],here)
        if (project, key) in seen:
            raise ValueError('Duplicate or conflicting interface major on one capability')
        seen.add((project, key))
    return value


def schema(value):
    if not isinstance(value, dict) or value.get('type') not in ('repo-path', 'url'):
        raise ValueError('schema must be a repo-path or HTTPS url pointer')
    fields = ({'type', 'path', 'commit', 'anchor'} if value['type'] == 'repo-path'
              else {'type', 'url', 'retrieved'}) | {'media_type', 'sha256'}
    if set(value) != fields:
        raise ValueError('schema has the wrong field set')
    pointer = {k: v for k, v in value.items() if k not in ('media_type', 'sha256') and v is not None}
    refs.valid_authority(pointer)
    if value['type'] == 'repo-path' and not refs.COMMIT.fullmatch(value.get('commit') or ''):
        raise ValueError('schema.commit must pin a full commit')
    if not isinstance(value['media_type'], str) or not re.fullmatch(r'[a-zA-Z0-9.+-]{1,100}/[a-zA-Z0-9.+-]{1,100}', value['media_type']):
        raise ValueError('schema.media_type must be a bounded media type')
    if not isinstance(value['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', value['sha256']):
        raise ValueError('schema.sha256 must pin the schema bytes')
    return value


def validate_content(payload):
    valid_key(payload.get('key'))
    for name, limit in (('name', 200), ('meaning', 2000)):
        refs._bounded_text(payload.get(name), name, limit)
    if not isinstance(payload.get('owner_project'), str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}', payload['owner_project']):
        raise ValueError('owner_project must name the exact defining area project')
    refs.valid_owner(payload.get('owner'))
    schema(payload.get('schema'))
    comp = payload.get('compatibility')
    if (not isinstance(comp, dict) or set(comp) != {'rule', 'change'}
            or comp['rule'] != 'additive-within-major' or comp['change'] not in ('initial', 'additive', BREAKING_CHANGE)):
        raise ValueError('compatibility must declare additive-within-major and initial, additive or ' + BREAKING_CHANGE)
    if comp['change'] == BREAKING_CHANGE:
        if '-draft.' not in payload['key']:
            raise ValueError(BREAKING_CHANGE + ' is allowed only on keys containing -draft.')
        if payload.get('operation') in ('propose', 'draft') or payload.get('revision') == 1:
            raise ValueError(BREAKING_CHANGE + ' requires a later revision of an existing draft key')
        decision = payload.get('decision_record')
        if not isinstance(decision, str) or not refs.ISSUE_ID.fullmatch(decision):
            raise ValueError(BREAKING_CHANGE + ' requires decision_record with a native decision ID')
    elif 'decision_record' in payload:
        raise ValueError('decision_record is reserved for ' + BREAKING_CHANGE)
    if payload.get('replaces') is not None:
        valid_key(payload['replaces'], 'replaces')
        a, b = KEY.fullmatch(payload['key']), KEY.fullmatch(payload['replaces'])
        if a[1] != b[1] or int(a[2]) != int(b[2]) + 1:
            raise ValueError('A new major replaces exactly the preceding major of the same interface')
    if payload.get('state') not in STATES:
        raise ValueError('state must be draft, accepted, deprecated or retired')
    if payload.get('review_by') is not None:
        refs._date(payload['review_by'], 'review_by')
    refs.valid_tags(payload.get('tags', []))


def operator_draft_attribution(actor, area):
    from coordination import identifier
    identifier(actor)
    if not isinstance(area, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}', area):
        raise ValueError('owner_project must name the exact defining area project')
    return 'written by host operator %s on behalf of area %s' % (actor, area)


def parse_attribution(value, area=None):
    if not isinstance(value, str):
        raise ValueError('attribution must name the host operator and defining area')
    match = ATTRIBUTION_PATTERN.fullmatch(value)
    if not match:
        raise ValueError('attribution must be "written by host operator X on behalf of area Y"')
    if area is not None and match[2] != area:
        raise ValueError('attribution area must match owner_project')
    return match[1], match[2]


def _eligible_host_operator(actor, operators):
    from http_authority import http_actor_id
    from reserved_comments import http_actor_like
    return (isinstance(actor, str) and bool(actor)
            and http_actor_id(actor) is None and not http_actor_like(actor)
            and actor in (operators or ()))


def _attribution_verified(record, author, operators):
    from http_authority import http_actor_id
    from reserved_comments import http_actor_like
    try:
        named_actor, named_area = parse_attribution(record['attribution'], record.get('owner_project'))
    except ValueError:
        return False
    if (author != named_actor or named_area != record.get('owner_project')
            or http_actor_id(named_actor) is not None or http_actor_like(named_actor)):
        return False
    if operators is None:
        return None
    return named_actor in operators


def validate_entry(record):
    if (not isinstance(record, dict)
            or not set(ENTRY_FIELDS) <= set(record) <= set(ENTRY_FIELDS) | set(OPTIONAL_ENTRY_FIELDS)
            or type(record['schema_version']) is not int or record['schema_version'] != 1):
        raise ValueError('interface entry has the wrong version or field set')
    core.positive_int(record['revision'], 'revision')
    validate_content(record)
    if 'attribution' in record:
        parse_attribution(record['attribution'], record['owner_project'])
    if record['acceptance_state'] == 'accepted' and record['review_by'] is None:
        raise ValueError('An accepted interface needs review_by')
    if record['acceptance_state'] not in ('draft', 'accepted') or record['successor'] is not None:
        raise ValueError('Interface lifecycle is state; shared acceptance must be draft or accepted')
    if content_hash(record) != record['sha256']:
        raise ValueError('Interface hash mismatch')
    return record


def parse_entry(body):
    if not isinstance(body, str) or not body.startswith(ENTRY_PREFIX):
        return None
    try:
        record = parse_json(body[len(ENTRY_PREFIX):])
        validate_entry(record)
        return record if canonical_bytes(record).decode() == body[len(ENTRY_PREFIX):] else None
    except (ValueError, TypeError, KeyError):
        return None


def entry_record(payload, revision, acceptance_state):
    record = {name: deepcopy(payload.get(name)) for name in CONTENT_FIELDS}
    if 'decision_record' in payload:
        record['decision_record'] = payload['decision_record']
    record['tags'] = list(payload.get('tags', []))
    record.update(schema_version=1, revision=revision, acceptance_state=acceptance_state, successor=None)
    ctx = _CONTEXT.get()
    if (ctx is not None and ctx.host_operator is not None
            and payload.get('operation') == 'revise' and acceptance_state == 'draft'):
        record['attribution'] = operator_draft_attribution(ctx.host_operator, record['owner_project'])
    record['sha256'] = content_hash(record)
    return validate_entry(record)


def write_time_rules(record):
    if record.get('review_by') is not None:
        today=date(*time.gmtime()[:3])
        review=refs._date(record['review_by'],'review_by')
        if review < today or review > refs._months_ahead(today,24):
            raise ValueError('review_by must be current and at most 24 months ahead')
    if record['schema']['type']=='url' and refs._date(record['schema']['retrieved'],'schema.retrieved') > date(*time.gmtime()[:3]):
        raise ValueError('schema.retrieved cannot be in the future')


def pre_write(payload, run, operators=None, project=None):
    ctx = _CONTEXT.get()
    if ctx is None:
        raise Refusal('Interface writes need an authorized project context')
    if payload['operation'] == 'accept':
        entry = KIND.find_entry(ctx.own(), payload['key'], ctx.operators)
        row = next(r for r in ctx.own() if r.get('id') == entry['native_id'])
        row = KIND.live_row(row, ctx.operators)[0]
        record = KIND.existing_revisions(row).get(payload['revision'])
        if record is not None:
            ctx.check_stored_authority(record)
            if record['owner_project'] not in ctx.areas()[0]:
                raise Refusal('Defining area is not a currently linked readable program member')
    if payload['operation'] in ('propose', 'revise', 'draft'):
        ctx.check_breaking_decision(payload)
        ctx.propose(payload)


def acceptance_rules(record, acceptance, run):
    ctx = _CONTEXT.get()
    if ctx is None:
        raise Refusal('Interface acceptance needs complete caller-authorized program coverage')
    ctx.accept(record)


def _receipt_metadata(prior):
    extra = {}
    if isinstance(prior, dict):
        for key in ('staging_provenance_verified', 'staging_accept_route', 'staging_escape_audit',
                    'staging_audit_repaired_by', 'staging_audit_excluded_comment_ids'):
            if key in prior:
                extra[key] = prior[key]
        if ('staging_audit_repaired_by' not in extra
                and isinstance(prior.get('staging_escape_audit'), dict)
                and isinstance(prior.get('reconciliation'), dict)):
            rec_actor = prior['reconciliation'].get('actor')
            if isinstance(rec_actor, str) and rec_actor:
                extra['staging_audit_repaired_by'] = rec_actor
    ctx = _CONTEXT.get()
    if ctx is not None:
        if ctx.staging_provenance_verified:
            extra['staging_provenance_verified'] = True
        if ctx.staging_accept_route is not None and 'staging_accept_route' not in extra:
            extra['staging_accept_route'] = ctx.staging_accept_route
        if ctx.staging_escape_audit is not None and 'staging_escape_audit' not in extra:
            extra['staging_escape_audit'] = dict(ctx.staging_escape_audit)
    return extra


def _reconcile_metadata(prior):
    if not isinstance(prior, dict):
        return {}
    extra = {key: prior[key] for key in ('staging_escape_audit', 'staging_provenance_verified',
                                         'staging_accept_route', 'staging_audit_repaired_by',
                                         'staging_audit_excluded_comment_ids')
             if key in prior}
    excluded = _RECONCILE_EXCLUDED_IDS.get()
    if excluded is not None and isinstance(prior.get('staging_escape_audit'), dict):
        prior_excluded = _excluded_audit_comment_ids(prior)
        prior_raw = prior['staging_audit_excluded_comment_ids'] if prior_excluded is not None else ()
        extra['staging_audit_excluded_comment_ids'] = list(dict.fromkeys([*prior_raw, *excluded]))
    return extra


KIND = keyed_entries.AnchoredKind(
    noun='interface', title='Interface', command='interface', type_label='interface',
    state_labels={'draft': 'interface:draft', 'accepted': 'interface:accepted'},
    key_prefix='interface-key:', family='interface-', entry_prefix=ENTRY_PREFIX,
    acceptance_prefix=ACCEPTANCE_PREFIX, journal='.interface-requests', source='interface-apply',
    accept_action='accept an interface', apply_command='admin.py interface-apply',
    reconcile_command='admin.py interface-reconcile', anchor_title='Interface: %s',
    anchor_description='Interface register anchor for %s. Use interface get %s; not a work item.',
    close_reason='interface register anchor (not a work item)', valid_key=valid_key,
    parse_entry=parse_entry, validate_entry=validate_entry, entry_record=entry_record,
    validate_content=validate_content, content_fields=REVISION_FIELDS,
    write_time_rules=write_time_rules, pre_write=pre_write, acceptance_rules=acceptance_rules,
    extra_records={'interface-verification':interface_verification.read_record},
    receipt_metadata=_receipt_metadata)
KIND.spec.pending_acceptance = True
KIND.spec.reconcile_metadata = _reconcile_metadata


def catalog(rows, operators=None):
    return KIND.catalog(rows, operators or ())


def view(entry, entries=(), verification=None, operators=None):
    record = entry.get('record') or entry.get('proposed')
    replacement=next((e['key'] for e in entries if e.get('state')=='accepted'
                      and e.get('record',{}).get('replaces')==entry.get('key')),None)
    evidence=verification(entry) if verification is not None else {'state':'compatibility-unverified','classification':'unknown','checked_directions':[]}
    proposed = entry.get('proposed')
    extra = {}
    warnings = list(entry.get('warnings') or [])
    if isinstance(record, dict) and 'attribution' in record:
        extra['attribution'] = record['attribution']
        author = entry.get('accepted_proposer') if entry.get('record') else entry.get('proposed_by')
        verified = _attribution_verified(record, author, operators)
        extra['attribution_verified'] = verified
        if verified is not True and entry.get('record') is not None:
            warnings.append({'code': 'unverified-attribution',
                             'detail': 'accepted record attribution does not match a verified eligible host operator author'})
    if isinstance(proposed, dict) and 'attribution' in proposed:
        extra['proposed_attribution'] = proposed['attribution']
        verified = _attribution_verified(proposed, entry.get('proposed_by'), operators)
        extra['proposed_attribution_verified'] = verified
        if verified is not True:
            warnings.append({'code': 'unverified-attribution',
                             'detail': 'pending draft attribution does not match a verified eligible host operator author'})
    if 'warnings' in entry or warnings:
        extra['warnings'] = warnings
    return dict(entry, replacement=replacement, lifecycle=(record['state'] if entry.get('record') else 'draft') if record else None,
                compatibility=evidence['state'], compatibility_evidence=evidence, trust='data', **extra)


def get(rows, key, operators=None, verification=None, origin=None):
    entries,_=catalog(rows,operators)
    answer = view(KIND.find_entry(rows, key, operators or ()), entries, verification, operators=operators)
    if origin is not None:
        row = next((row for row in rows if row.get('id') == answer.get('native_id')), None)
        source = origin(row, answer)
        if source is not None:
            answer['proposal_origin'] = source
    return answer


def read(args, run, operators=None, verification=None, origin=None):
    rest = [v for v in args if v != '--json']
    if rest[:1] == ['get'] and len(rest) == 2:
        return get(KIND.read_rows(run), valid_key(rest[1]), operators, verification, origin)
    if not rest or rest[0] != 'list':
        raise ValueError('interface get KEY | list [--offset N --limit N] | propose|revise --file FILE')
    opts = {'offset': 0, 'limit': 20}
    if len(rest[1:]) % 2:
        raise ValueError('interface list needs --offset/--limit values')
    for flag, val in zip(rest[1::2], rest[2::2]):
        if flag not in ('--offset', '--limit') or not re.fullmatch(r'[0-9]{1,6}', val):
            raise ValueError('Invalid interface page')
        opts[flag[2:]] = int(val)
    if not 1 <= opts['limit'] <= PAGE_MAX:
        raise ValueError('Interface limit must be 1..50')
    entries, incomplete = catalog(KIND.read_rows(run), operators)
    entries = sorted(entries, key=lambda e: e.get('key') or '')
    page = entries[opts['offset']:opts['offset'] + opts['limit']]
    return {'schema_version': 1, 'items': [view(e,entries,verification,operators=operators) for e in page], 'total': len(entries),
            'next_offset': opts['offset'] + len(page) if opts['offset'] + len(page) < len(entries) else None,
            'coverage': {'complete': not incomplete and all(e['state'] not in ('malformed', 'unsupported', 'conflicted') for e in entries),
                         'incomplete': incomplete}, 'compatibility': 'compatibility-unverified'}


def retained_interface_declarations(kind, row, project, approved=None):
    """Identity of every retained approved declaration, never today's authority.

    Resolve local and explicit tokens through the ordinary interface grammar so
    equivalent duplicates preserve the same pinned project/key/revision and role.
    """
    approved = kind.retained_approved_revisions(row) if approved is None else approved
    declarations = set()
    for record in approved:
        items = record.get('interfaces', [])
        valid_interfaces(items, project)
        for item in items:
            target, key, revision = token(item['iface'], project)
            if target is None:
                raise ValueError('The project is required to judge a local interface declaration')
            declarations.add((item['role'], target, key, revision))
    return declarations


def release_interface_declarations(kind,row,project,operators,*,preserving=False):
    """The release side keeps uncertain history; a remaining side must still read it.

    A canonical honoured retirement is irreversible withdrawal. An inert retirement
    cannot withdraw history. A historical or voided copy alone is not preservation:
    the newest retained approval must be unambiguous and still the current record.
    """
    approved=kind.retained_approved_revisions(row)
    historical=retained_interface_declarations(kind,row,project,approved=approved)
    view=kind.entry_view(row,operators);current=view.get('record')
    if (view.get('state')=='superseded' and current is not None
            and current.get('acceptance_state')=='superseded'):
        return set()
    if not preserving:
        return historical
    if view.get('state')!='accepted' or current is None or not approved:
        return set()
    newest=max(record['revision'] for record in approved)
    hashes={record['sha256'] for record in approved if record['revision']==newest}
    if len(hashes)!=1 or current['revision']!=newest or current['sha256'] not in hashes:
        return set()
    return retained_interface_declarations(kind,row,project,approved=[current])


class ProgramContext:
    """Authorized read adapter. None means unreadable, failed or unavailable, never empty.

    read_project must check the caller BEFORE I/O; it returns a complete exported snapshot.
    The outer deployment mutation lock serializes graph/capability changes with accept.
    """
    def __init__(self, project, read_project, *, operators=(), memberships=None, users=None, may_propose=None,
                 authority_state=None, may_read=None, host_operator=None, breaking_writes=False):
        self.project, self.read_project = project, read_project
        self.operators = operators
        self.memberships, self.users = memberships, users
        self.may_propose = may_propose
        self.authority_state = authority_state
        self.may_read = may_read
        self.host_operator = host_operator
        self.breaking_writes = breaking_writes
        self.frozen = False
        self.cache = {}
        self._anchor_indexes = {}
        self._row_indexes = {}
        self.web_draft_lineage = None
        self.web_draft_proof = None
        self.host_escape_hatch = None
        self.escape_reason = None
        self.staging_provenance_verified = False
        self.staging_accept_route = None
        self.staging_escape_audit = None

    def rows(self, project):
        if self.may_read is not None and not self.may_read(project):return None
        if project not in self.cache and self.frozen:return None
        if project not in self.cache:
            try:
                rows = self.read_project(project)
                # Native exported rows without project_id are scoped by this adapter's reader.
                if not isinstance(rows, list) or any(not isinstance(r, dict) or r.get('malformed') or r.get('project_id', project) != project for r in rows):
                    rows = None
                self.cache[project] = rows
            except (ValueError, OSError, RuntimeError):
                self.cache[project] = None
        return self.cache[project]

    def row(self,project,native_id):
        rows=self.rows(project)  # Re-gate current read authority, even with an index.
        if rows is None or not isinstance(native_id,str):return None
        cached=self._row_indexes.get(project)
        if cached is None or cached[0] is not rows or cached[1]!=len(rows):
            index={}
            for item in rows:
                identity=item.get('id')
                if isinstance(identity,str):
                    index[identity]=None if identity in index else item
            self._row_indexes[project]=(rows,len(rows),index)
        return self._row_indexes[project][2].get(native_id)

    def anchors_by_key(self,kind,project):
        rows=self.rows(project)
        if rows is None:return None
        key=(project,kind.key_prefix);cached=self._anchor_indexes.get(key)
        if cached is None or cached[0] is not rows or cached[1]!=len(rows):
            try:
                index={}
                for item in rows:
                    for label in kind.key_labels(item):
                        index.setdefault(label,[]).append(item)
            except (ValueError,TypeError,KeyError,AttributeError):
                index=None  # Unknown inventory is cached as unknown, never empty.
            self._anchor_indexes[key]=(rows,len(rows),index)
        return self._anchor_indexes[key][2]

    def own(self):
        rows = self.rows(self.project)
        if rows is None:
            raise Refusal('Program snapshot is unavailable; no interface acceptance was written')
        return rows

    def prepare(self, payload=None):
        """Read each possible area before the write's project/authority boundary.

        Semantic records are stable under the deployment mutex. Authority can change
        during these snapshots, so the effect refreshes it and every cached read is
        gated again. A newly readable area missing from this snapshot is incomplete,
        never fetched while holding authority.
        """
        import program_links
        entries,_=refs.KIND.catalog(self.own(),self.operators)
        candidates=[]
        for entry in entries:
            side=program_links.side_of(entry.get('key'))
            if side and side[0]=='program' and self.coverage_state(refs.KIND,entry,self.project,link=True) not in ('withdrawn','never-accepted'):
                candidates.append(side[1])
        candidates=sorted(set(candidates))
        if len(candidates)>AREA_MAX:
            self.frozen=True
            return self
        if payload is not None:
            target=payload
            if payload.get('operation')=='accept':
                entries,_=catalog(self.own(),self.operators)
                entry=next((e for e in entries if e.get('key')==payload.get('key')),None)
                row=next((r for r in self.own() if entry and r.get('id')==entry.get('native_id')),None)
                target=KIND.existing_revisions(KIND.live_row(row,self.operators)[0]).get(payload.get('revision'),{}) if row else {}
            elif payload.get('operation')=='revise':
                entries,_=catalog(self.own(),self.operators)
                entry=next((e for e in entries if e.get('key')==payload.get('key')),None)
                stored_rec=(entry.get('record') or entry.get('proposed')) if entry else None
                target={'owner_project':stored_rec['owner_project']} if isinstance(stored_rec,dict) and stored_rec.get('owner_project') else {}
            # Draft publication and ordinary acceptance need only the defining pair;
            # only accepting retirement inventories all possible consumers.
            if payload.get('operation')!='accept' or target.get('state')!='retired':
                candidates=[area for area in candidates if area==target.get('owner_project')]
        for area in candidates:self.rows(area)
        self.frozen=True
        return self

    def compatibility(self,entry,*,verifiers=(),config=None,journal=None,owners=None):
        fallback={'state':'compatibility-unverified','classification':'unknown','checked_directions':[]}
        if not entry.get('interface_verifications'):return fallback
        try:
            rows=self.own();row=next(r for r in rows if r.get('id')==entry.get('native_id'))
            record=entry.get('record') or entry.get('proposed')
            if not record:return fallback
            repository=interface_verification.configured_repository(config,record['owner_project'])
            return interface_verification.derive(entry,row,self.project,operators=self.operators,
                verifiers=verifiers,repository=repository,state=self.authority_state,rows=rows,journal=journal,owners=owners,
                bindings=interface_verification.configured_bindings(config),independent=bool((config or {}).get('independent_approval') or ((self.authority_state or {}).get('settings_seen') or {}).get('approval_by_another_party')))
        except (ValueError,TypeError,KeyError,OSError,StopIteration):return fallback

    def set_authority(self,state):
        self.authority_state=state
        self.memberships=state.get('memberships')
        self.users=state.get('users')

    def coverage_state(self, kind, entry, project, *, link=False):
        """Inventory every capability anchor, including those selection hides."""
        selected = self._anchor_coverage_state(kind, entry, project, link=link)
        if link or selected == 'incomplete':
            return selected
        rows = self.rows(project)
        if rows is None or not entry.get('key'):
            return 'incomplete'
        try:
            label = kind.key_label(entry['key'])
            index=self.anchors_by_key(kind,project)
            if index is None:return 'incomplete'
            for row in index.get(label,()):
                if row.get('id') == entry.get('native_id') or label not in kind.key_labels(row):
                    continue
                other = kind.entry_view(row, self.operators)
                # Match the canonical key-anchor rule for a readable slug collision.
                # An unreadable row cannot prove it belongs to another key.
                if (other.get('state') not in ('malformed', 'unsupported', 'incomplete')
                        and other.get('key') not in (None, entry['key'])):
                    continue
                status = self._anchor_coverage_state(kind, other, project)
                if status in ('live', 'incomplete'):
                    # A non-selected live declaration must not vanish from usage;
                    # resolve the duplicate first rather than claiming completeness.
                    return 'incomplete'
        except (ValueError, TypeError, KeyError, AttributeError):
            return 'incomplete'
        return selected

    def _anchor_coverage_state(self, kind, entry, project, *, link=False):
        """One retirement rule for sides and capabilities, including inert approvals.

        A historical approval is not a never-accepted draft merely because today's
        allowlist/account/role/grant no longer admits it. Only an actual withdrawal
        or a record with no acceptance evidence at all is outside this inventory.
        """
        if entry.get('state') in ('malformed','unsupported','conflicted'):
            return 'incomplete'
        rows=self.rows(project)
        row=self.row(project,entry.get('native_id'))
        if row is None:return 'incomplete'
        try:
            live=kind.live_row(row,self.operators)[0]
            kind.existing_revisions(live)  # Current unvoided revision conflicts still refuse.
            # Historical presence is not a single-writer ledger: a removed
            # operator's evidence can coexist with a current re-acceptance.
            # Parse individual retained comments, leaving malformed void targets
            # out without losing a well-formed former declaration.
            approved = kind.retained_approved_revisions(row)
            if not link:
                # Ordinary capabilities never admitted to the interface graph do
                # not become unknown consumers when their staff leave. Inspect
                # retained approvals too: an inert/voided former declaration must
                # still fail closed, including a later empty withdrawal.
                declared=bool(retained_interface_declarations(kind,row,project,approved=approved))
                if not declared:return 'never-accepted'
            if entry.get('acceptance_inert'):return 'incomplete'
            record=entry.get('record')
            if entry.get('state') in ('accepted','superseded') and record is not None:
                if link:
                    import program_links
                    # A withdrawal must itself still have a live owner/operator
                    # approval; an inert "left" record is not proof of absence.
                    if not program_links.owner_or_operator(entry.get('accepted_by'),project,self.memberships,self.users):
                        return 'incomplete'
                    side=program_links.side_of(entry.get('key'))
                    other=side[1] if side and side[0]=='program' else self.project
                    status,_=program_links.side_status(entry,project,other,self.memberships,self.users)
                    if status=='left':return 'withdrawn'
                    return 'live' if status=='in' else 'incomplete'
                # A retirement the canonical reader honours is irreversible;
                # later staff turnover cannot make its old consumers live again.
                # An inert/unhonoured retirement was refused above instead.
                if record['acceptance_state']=='superseded':return 'withdrawn'
                if not self.proposer_holds(entry.get('accepted_by'),project):return 'incomplete'
                if not record.get('interfaces'):
                    return 'withdrawn'
                return 'live'
            # An approval hidden by a void is still not "never accepted". It takes
            # an explicit withdrawal to prove that its former consumers vanished.
            return 'incomplete' if approved else 'never-accepted'
        except (ValueError,TypeError,KeyError):
            return 'incomplete'

    def areas(self):
        import program_links
        entries, incomplete = refs.KIND.catalog(self.own(), self.operators)
        candidates = []
        complete = not incomplete
        for e in entries:
            if e['state'] in ('malformed','unsupported','conflicted'):complete=False
            side = program_links.side_of(e.get('key'))
            if not side or side[0] != 'program':continue
            status=self.coverage_state(refs.KIND,e,self.project,link=True)
            if status=='incomplete':complete=False
            if status=='live':candidates.append(side[1])
        if len(candidates) > AREA_MAX:
            return [], False, len(candidates)
        linked, unavailable = [], 0
        for area in candidates:
            rows = self.rows(area)
            if rows is None:
                unavailable += 1
                complete = False
                continue
            others, inc = refs.KIND.catalog(rows, self.operators)
            selected = [e for e in others if e.get('key') == program_links.MEMBER_OF]
            if inc or any(e['state'] in ('malformed','unsupported','conflicted') for e in others):complete=False
            if len(selected)==1:
                status=self.coverage_state(refs.KIND,selected[0],area,link=True)
                if status=='incomplete':complete=False
                if status=='live':linked.append(area)
        return linked, complete, unavailable

    def usage(self):
        import capability_records
        areas, complete, hidden = self.areas()
        links = []
        for area in [self.project, *areas]:
            entries, incomplete = capability_records.catalog(self.rows(area), self.operators)
            if incomplete or any(e['state'] in ('malformed', 'unsupported', 'conflicted') for e in entries):
                complete = False
            for e in entries:
                status=self.coverage_state(capability_records.KIND,e,area)
                if status=='incomplete':complete=False
                record = e.get('record')
                if status=='live' and e['state'] == 'accepted' and record:
                    try: valid_interfaces(record.get('interfaces',[]),area)
                    except ValueError:
                        complete=False
                        continue
                    for item in record.get('interfaces', []):
                        project, key, revision = token(item['iface'], area)
                        if project == self.project:
                            if item['role']=='provides' and not self.accepted_pin(key,revision):
                                continue
                            links.append(dict(item, project=area, key=key, minimum=revision))
        return links, {'complete': complete, 'read_areas': len(areas), 'unavailable_areas': hidden}

    def accepted_pin(self,key,revision):
        try:
            entry=KIND.find_entry(self.own(),key,self.operators)
            if entry['state']!='accepted':return False
            row=next(r for r in self.own() if r.get('id')==entry.get('native_id'))
            row=KIND.live_row(row,self.operators)[0]
            rec=KIND.existing_revisions(row).get(revision)
            evidence=KIND.live_acceptances(row,self.operators).get(revision)
            return bool(rec and rec['acceptance_state']=='accepted' and evidence and evidence['record_sha256']==rec['sha256'])
        except (ValueError,StopIteration):return False

    def stored_owner(self, key):
        entries, incomplete = catalog(self.own(), self.operators)
        if incomplete or any(e['state'] in ('malformed','unsupported','conflicted') for e in entries):
            raise Refusal('Interface catalog is incomplete; authority cannot be established')
        entry = next((e for e in entries if e['key'] == key), {})
        records = [entry.get('record'), entry.get('proposed')]
        if entry.get('native_id') is not None:
            row = next(r for r in self.own() if r.get('id') == entry['native_id'])
            live = KIND.live_row(row,self.operators)[0]
            records = list(KIND.existing_revisions(live).values())
        owners = {r['owner_project'] for r in records if r is not None}
        if len(owners) > 1:
            raise Refusal('Stored interface revisions disagree about the defining area')
        return next(iter(owners), None)

    def proposer_holds(self, actor, area):
        from http_authority import http_actor_id, still_coordinates
        head = http_actor_id(actor)
        if head is None:
            return actor in self.operators
        state = self.authority_state or {}
        if head.startswith('agent_'):
            agent = (state.get('agents') or {}).get(head) or {}
            descriptor = {'kind':'agent', 'agent_id':head, 'user_id':agent.get('owner')}
        else:
            descriptor = {'kind':'person', 'user_id':head}
        role = ((state.get('memberships') or {}).get(area) or {}).get(descriptor.get('user_id'))
        return role in ('owner','coordinator') and still_coordinates(state, descriptor, area)

    def check_stored_authority(self, record, revision=None):
        owner = self.stored_owner(record['key'])
        if owner is not None and owner != record['owner_project']:
            raise Refusal('An interface revision cannot change its defining area')
        entries, _ = catalog(self.own(), self.operators)
        selected = next((e for e in entries if e['key'] == record['key']), {})
        if selected.get('native_id') is not None:
            row = next(r for r in self.own() if r.get('id') == selected['native_id'])
            row = KIND.live_row(row, self.operators)[0]
            existing = KIND.existing_revisions(row)
            self.staging_provenance_verified = False
            self.staging_accept_route = None
            self.staging_escape_audit = None
            target_rev = revision or record['revision']
            draft_target = (target_rev - 1
                            if record.get('acceptance_state') == 'accepted' and target_rev > 1
                            else target_rev)
            if self.web_draft_lineage is not None:
                lineage = self.web_draft_lineage(row, existing)
                if lineage is False:
                    raise Refusal('Verified JJBP staging provenance and current staging authority are required to accept this draft')
                if lineage is True:
                    self.staging_provenance_verified = True
                    self.staging_accept_route = 'web'
            rev_authors = KIND.revision_authors_on(row)
            accepted_before = [rev for rev, rec in existing.items()
                               if rec.get('acceptance_state') in ('accepted', 'superseded') and rev < draft_target]
            floor = max(accepted_before) if accepted_before else 0
            attributed = []
            for rev, rec in sorted(existing.items()):
                if floor < rev <= draft_target and rec.get('acceptance_state') == 'draft' and 'attribution' in rec:
                    named_actor, named_area = parse_attribution(rec['attribution'], rec['owner_project'])
                    if rev_authors.get(rev) != named_actor or named_area != record['owner_project']:
                        raise Refusal('Stored draft attribution does not match its native author and defining area')
                    attributed.append(named_actor)
            cycle_staging = None
            if self.host_escape_hatch is not None and _eligible_host_operator(self.host_operator, self.operators):
                # r6-3: inspect bound revisions in (floor, draft_target] BEFORE proposer_holds so
                # self-acceptance is blocked and every bound-cycle operator accept is audited.
                cycle_staging = self.host_escape_hatch(row, existing, draft_target, self.host_operator)
            authors = KIND.draft_authors_for(row, draft_target, existing)
            def holds(author):
                result = self.web_draft_proof(row, existing, author) if self.web_draft_proof is not None else None
                if result is False:
                    raise Refusal('Verified JJBP staging provenance and current staging authority are required to accept this draft')
                if result is not None:
                    if result is True:
                        self.staging_provenance_verified = True
                        self.staging_accept_route = 'web'
                    return result
                if self.proposer_holds(author, record['owner_project']):
                    return True
                if cycle_staging is not None and cycle_staging['hatch_eligible_target']:
                    authored = [rev for rev in sorted(existing)
                                if floor < rev <= draft_target
                                and (existing.get(rev) or {}).get('acceptance_state') == 'draft'
                                and rev_authors.get(rev) == author]
                    bound_for_author = set(cycle_staging['bound_by_author'].get(author) or ())
                    if authored and all(rev in bound_for_author for rev in authored):
                        return True
                return False
            if not authors or not all(holds(author) for author in authors):
                raise Refusal('The stored draft proposer no longer coordinates its defining area')
            if cycle_staging is not None:
                self.staging_accept_route = 'operator'
                if cycle_staging['verified']:
                    self.staging_provenance_verified = True
                reason = self.escape_reason or 'operator escape-hatch acceptance of bound JJBP staging draft'
                self.staging_escape_audit = {
                    'operator': self.host_operator,
                    'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'program': self.project,
                    'key': record['key'],
                    'target': row['id'],
                    'target_revision': draft_target,
                    'revision': draft_target + 1,
                    'bound_revisions': list(cycle_staging['bound_revisions']),
                    'reason': reason,
                    'verified_staging_provenance': bool(cycle_staging['verified']),
                }
            if any(not _eligible_host_operator(named_actor, self.operators) for named_actor in attributed):
                raise Refusal('Stored draft attribution requires an eligible configured host operator')

    def reconcile_deprecation(self, first, predecessor, actor):
        """A listed operator explicitly proposes the stored state-only recovery leg.

        This does not re-accept the first leg or borrow its demoted proposer. The
        operator is this leg's new accountable proposer, with fresh bound evidence.
        """
        if not self.proposer_holds(actor,first['owner_project']) or actor not in self.operators:
            raise Refusal('Explicit deprecation recovery needs a currently configured operator')
        for record in (first,predecessor):
            if self.stored_owner(record['key'])!=record['owner_project']:
                raise Refusal('Stored defining area changed; deprecation recovery refused')
        if first['owner_project']!=predecessor['owner_project'] or first['owner_project'] not in self.areas()[0]:
            raise Refusal('Deprecation recovery needs the stored currently linked defining area')

    def propose(self, payload):
        area = payload['owner_project']
        owner = self.stored_owner(payload['key'])
        if owner is not None and owner != area:
            raise Refusal('An interface revision cannot change its defining area')
        if self.host_operator is not None and payload.get('operation') == 'revise':
            if owner is None:
                raise Refusal('Unknown interface key %s; use interface list to see the catalog, or '
                              'admin.py interface-apply with operation "draft" to create revision 1.'
                              % payload['key'])
            if not _eligible_host_operator(self.host_operator, self.operators) or not self.proposer_holds(self.host_operator, area):
                raise Refusal('Host operator %s must be an eligible configured host operator and satisfy the stored proposer check for defining area %s'
                              % (self.host_operator, area))
        if self.may_propose is not None and not self.may_propose(area):
            raise Refusal('Proposing an interface needs coordination in its defining area')
        areas, complete, _ = self.areas()
        if area not in areas:
            raise Refusal('The defining area must be a currently linked readable program member')

    def check_breaking_decision(self, record):
        if record['compatibility']['change'] != BREAKING_CHANGE:
            return
        require_breaking_writes(record, self)
        # This context is the program in whose register the interface is stored.
        if self.rows(self.project) is None:
            raise Refusal('Program snapshot is unavailable to verify decision_record')
        decision = self.row(self.project, record['decision_record'])
        if decision is None:
            raise Refusal('decision_record must name an existing decision in the program')
        if decision.get('issue_type') != 'decision':
            raise Refusal('decision_record must have native issue type decision')

    def accept(self, record):
        entries, incomplete = catalog(self.own(), self.operators)
        if incomplete or any(e['state'] in ('malformed', 'unsupported', 'conflicted') for e in entries):
            raise Refusal('Interface catalog is incomplete; acceptance refused')
        self.check_stored_authority(record)
        self.check_breaking_decision(record)
        areas, _complete, _hidden = self.areas()
        if record['owner_project'] not in areas:
            raise Refusal('Defining area is not a currently linked readable program member')
        selected = next((e for e in entries if e['key'] == record['key']), None)
        if selected is not None:
            row = next((r for r in self.own() if r.get('id') == selected['native_id']), None)
            if row is not None:
                row = KIND.live_row(row,self.operators)[0]
                stored = KIND.existing_revisions(row).get(record['revision'])
                evidence = KIND.live_acceptances(row,self.operators).get(record['revision'])
                if stored == record and evidence and evidence['record_sha256'] == record['sha256']:
                    return  # native-identical replay; core still checks identity, actor and F3
            if record['revision'] == 1:
                raise Refusal('Interface key %s already exists; use admin.py interface-apply with operation '
                              '"revise" for later revisions' % record['key'])
        areas, _complete, _hidden = self.areas()
        if record['owner_project'] not in areas:
            raise Refusal('Defining area is not a currently linked readable program member')
        current = next((e.get('record') for e in entries if e['key'] == record['key']), None)
        lifecycle_only = (current is not None and record['state'] in ('deprecated','retired')
                          and record['state'] != current['state']
                          and all(record.get(k) == current.get(k) for k in REVISION_FIELDS if k != 'state'))
        if current is None:
            if record['compatibility']['change'] != 'initial' or record['state'] != 'accepted':
                raise Refusal('The first accepted interface declares initial and state accepted')
            major = int(KEY.fullmatch(record['key'])[2])
            if any(e.get('record') and KEY.fullmatch(e['key'])[1]==KEY.fullmatch(record['key'])[1] for e in entries) and record['replaces'] is None:
                raise Refusal('A new major must name the preceding major in replaces')
            if record['replaces'] is not None:
                predecessor = next((e for e in entries if e['key'] == record['replaces']), None)
                if predecessor and predecessor.get('proposed') is not None:
                    raise Refusal('Predecessor has a pending draft; new major acceptance refused')
                prior = predecessor.get('record') if predecessor else None
                if prior is None or prior['owner_project'] != record['owner_project']:
                    raise Refusal('replaces must name an accepted preceding major of the same defining area')
                if prior['state'] not in ('deprecated', 'retired'):
                    require_breaking_writes(prior, self)
        else:
            if current['state'] == 'retired':
                raise Refusal('A retired interface major cannot be reactivated')
            if record['owner_project'] != current['owner_project'] or record['replaces'] != current['replaces']:
                raise Refusal('An interface revision cannot change its defining area or replacement')
            if not lifecycle_only and record['compatibility']['change'] not in ('additive', BREAKING_CHANGE):
                raise Refusal('Later revisions within a major must declare additive')
            if record['state'] == 'draft':
                raise Refusal('An accepted revision cannot have draft lifecycle')
        if record['state'] == 'retired':
            if not lifecycle_only:
                raise Refusal('Retirement changes only state')
            usage, coverage = self.usage()
            consumers = [u for u in usage if u['key'] == record['key'] and u['role'] == 'consumes']
            if not coverage['complete'] or consumers:
                raise Refusal('Retirement refused: %s coverage; %d areas unavailable; %d known current consumers' %
                              ('complete' if coverage['complete'] else 'incomplete',coverage['unavailable_areas'],len(consumers)))


def flags(record, usage, complete, compatibility='compatibility-unverified'):
    same = [u for u in usage if u['key'] == record['key']]
    consumers = [u for u in same if u['role'] == 'consumes']
    providers = [u for u in same if u['role'] == 'provides']
    result = [] if compatibility=='additive' else [compatibility]
    if consumers and record['state'] in ('deprecated', 'retired'):
        result.append('consumes-' + record['state'])
    if complete:
        if not same:
            result.append('orphan')
        if any(not any(p['minimum'] >= c['minimum'] for p in providers) for c in consumers):
            result.append('no-provider')
        if any(c['minimum'] >= record['revision'] for c in consumers) and not any(p['minimum'] >= record['revision'] for p in providers):
            result.append('provider-behind')
    return result


def apply_native(payload, actor, run, project, operator=False, operators=None, web_coordinator=False,
                 party_check=None, web_service=False, draft_hooks=None):
    # The route supplies context; the core owns all revision/evidence/CAS/replay writes.
    return KIND.apply_native(payload, actor, run, project, operator=operator, operators=operators,
                             web_coordinator=web_coordinator, party_check=party_check, web_service=web_service,
                             draft_hooks=draft_hooks)


def validate_transition(plan):
    fields={'schema_version','operation_id','sha256','actor','id','revision','status','record','evidence'}
    if not isinstance(plan,dict) or set(plan)!=fields or type(plan['schema_version']) is not int or plan['schema_version']!=1:
        raise ValueError('Malformed interface transition receipt')
    core.validate_receipt(plan)
    core.text(plan['operation_id'],'operation_id')
    if plan['status'] not in ('pending','complete'):
        raise ValueError('Interface transition cannot be released or discarded')
    validate_entry(plan['record'])
    evidence=KIND.parse_acceptance(plan['evidence'])
    if (evidence is None or evidence['id']!=plan['id'] or evidence['revision']!=plan['revision']
            or evidence['record_sha256']!=plan['record']['sha256'] or evidence['operator']!=plan['actor']
            or plan['record']['state']!='deprecated' or plan['record']['acceptance_state']!='accepted'
            or plan['record']['revision']!=plan['revision']):
        raise ValueError('Interface transition evidence is not bound to its exact record')
    return plan


def _finish_deprecation(payload,actor,run,project,operators,accepted):
    """Retryable second leg of new-major acceptance, never a cross-entry atomicity claim.

    The caller already passed ordinary F3/G1 checks for the new major. This leg can
    change ONLY the predecessor's lifecycle state; it cannot replace schema/meaning.
    Evidence is posted before the revision just like the shared core. The persistent
    plan fixes exact bytes across a crash between those two native comments.
    """
    import hashlib
    from coordination import atomic
    if not accepted.get('replaces'):
        return
    directory=Path(project)/'.interface-transitions'
    if directory.is_symlink():raise ValueError('Interface transition directory must not be a symlink')
    directory.mkdir(mode=0o700,exist_ok=True)
    identity=content_hash({'operation_id':payload['operation_id']})
    path=directory/(identity+'.json')
    digest=content_hash(payload)
    if path.exists() or path.is_symlink():
        plan=validate_transition(core.read_host_json(path))
        if plan['operation_id']!=payload['operation_id'] or plan['sha256']!=digest or (plan['status']!='complete' and plan['actor']!=actor):
            raise Refusal('Interface transition identity differs; use the original operation and actor')
    else:
        key=accepted['replaces']
        rows=KIND.read_key_rows(run,key)
        predecessor=KIND.find_entry(rows,key,operators or ())
        previous=predecessor.get('record')
        if previous is not None and previous['owner_project']!=accepted['owner_project']:
            raise Refusal('Predecessor defining area differs; deprecation remains pending')
        if previous is None or predecessor['state']!='accepted':
            raise Refusal('Predecessor is not readable and accepted; deprecation is pending')
        if previous['state'] in ('deprecated','retired'):
            return
        if predecessor.get('proposed') is not None:
            raise Refusal('Predecessor has a pending draft; deprecation is pending, not complete')
        row=next(r for r in rows if r['id']==predecessor['native_id'])
        revisions=KIND.existing_revisions(KIND.live_row(row,operators or ())[0])
        record=deepcopy(previous)
        record.update(revision=max(revisions)+1,state='deprecated')
        record['sha256']=content_hash(record)
        validate_entry(record)
        require_breaking_writes(record)
        bound=core.bind_acceptance(payload['acceptance'],record)
        _,body=KIND.acceptance_evidence(bound,row['id'],record['revision'],record,actor)
        plan={'schema_version':1,'operation_id':payload['operation_id'],'sha256':digest,'actor':actor,
              'id':row['id'],'revision':record['revision'],'status':'pending','record':record,'evidence':body}
        validate_transition(plan)
        atomic(path,plan,mode=0o600)
    return resume_transition(path,plan,run,operators)


def resume_transition(path,plan,run,operators):
    from coordination import atomic
    validate_transition(plan)
    actor=plan['actor']
    if plan['status']=='complete':return
    require_breaking_writes(plan['record'])
    rows=KIND.shown(run,[plan['id']]);row=rows[0] if len(rows)==1 else None
    if row is None:raise Refusal('Predecessor disappeared; transition remains pending')
    revisions=KIND.existing_revisions(KIND.live_row(row,operators or ())[0])
    wanted=plan['record'];number=wanted['revision']
    if number in revisions and revisions[number]!=wanted:
        raise Refusal('Predecessor changed at the deprecation revision; transition remains pending')
    if any(n>number for n in revisions):
        raise Refusal('Predecessor advanced beyond pending transition; reconcile before retrying')
    if number not in revisions:
        prior=revisions.get(number-1)
        if prior is None or any(prior.get(k)!=wanted.get(k) for k in REVISION_FIELDS if k!='state'):
            raise Refusal('Predecessor content changed; transition remains pending')
    # Re-read each leg to reconcile a lost write response without duplicating a comment.
    for body in (plan['evidence'],KIND.entry_comment(wanted)):
        current=KIND.shown(run,[plan['id']])[0]
        if not any(c.get('text')==body and c.get('author')==actor for c in current.get('comments',[]) if isinstance(c,dict)):
            run(['comments','add',plan['id'],body,'--json'])
    plan['status']='complete';atomic(path,plan,mode=0o600)


# Retain the core as the single native write entry, then complete the state-only second leg.
_core_apply=apply_native


def _escape_hatch_audit_note(audit):
    if (not isinstance(audit, dict)
            or not isinstance(audit.get('operator'), str) or not audit['operator']
            or type(audit.get('revision')) is not int
            or not isinstance(audit.get('target'), str) or not audit['target']
            or not isinstance(audit.get('key'), str) or not audit['key']
            or type(audit.get('target_revision')) is not int
            or not isinstance(audit.get('bound_revisions'), list)
            or any(type(r) is not int for r in audit['bound_revisions'])
            or not isinstance(audit.get('reason'), str)):
        raise ValueError('Malformed staging escape-hatch audit record')
    return ('JJBP staging escape-hatch acceptance by %s: revision %d (target %s %s rev %d, bound %s): %s'
            % (audit['operator'], audit['revision'], audit['target'], audit['key'],
               audit['target_revision'], ','.join(str(r) for r in audit['bound_revisions']),
               audit['reason']))


def _comment_id(comment):
    cid = comment.get('id')
    if isinstance(cid, bool) or not isinstance(cid, (str, int)):
        return None
    text = str(cid)
    return text if text else None


def _matching_audit_comment_ids(row, note, exclude_author=None):
    ids = []
    for c in row.get('comments', []):
        if not isinstance(c, dict) or c.get('text') != note:
            continue
        if exclude_author is not None and c.get('author') == exclude_author:
            continue
        cid = _comment_id(c)
        if cid is not None:
            ids.append(cid)
    return ids


def _excluded_audit_comment_ids(receipt):
    if not isinstance(receipt, dict):
        return None
    raw = receipt.get('staging_audit_excluded_comment_ids')
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        return None
    return frozenset(raw)


def _has_escape_hatch_audit_comment(row, note, allowed_authors, excluded_ids=None):
    for c in row.get('comments', []):
        if not isinstance(c, dict) or c.get('text') != note or c.get('author') not in allowed_authors:
            continue
        if excluded_ids is not None:
            cid = _comment_id(c)
            if cid is None or cid in excluded_ids:
                continue
        return True
    return False


def _recorded_repair_authors(receipt):
    authors = []
    if isinstance(receipt, dict):
        repaired_by = receipt.get('staging_audit_repaired_by')
        if isinstance(repaired_by, str) and repaired_by:
            authors.append(repaired_by)
        reconciliation = receipt.get('reconciliation')
        if isinstance(reconciliation, dict):
            rec_actor = reconciliation.get('actor')
            if isinstance(rec_actor, str) and rec_actor:
                authors.append(rec_actor)
    return tuple(authors)


def _ensure_escape_hatch_audit_comment(run, issue_id, audit, row=None, author=None, extra_authors=(),
                                       excluded_ids=None):
    note = _escape_hatch_audit_note(audit)
    allowed = {audit['operator']}
    if author is not None:
        allowed.add(author)
    allowed.update(a for a in extra_authors if isinstance(a, str) and a)
    current = row if row is not None else KIND.shown(run, [issue_id])[0]
    if not _has_escape_hatch_audit_comment(current, note, allowed, excluded_ids=excluded_ids):
        # Residual (R11-N2, PM ruling option b): if the CLI dies while this `bd comments add`
        # child is in flight, the CLI locks release before the child settles and a successor
        # can write a second audit note. The worst outcome is a duplicate note from an
        # authorised operator, with no authority gain (P2 follow-up: native idempotency key).
        run(['comments', 'add', issue_id, note, '--json'])
    return note


def _is_regular_dir(path):
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _confirm_accept_revision_landed(row, receipt, operation_id, operators=None):
    if (not isinstance(receipt, dict) or receipt.get('operation') != 'accept'
            or not isinstance(receipt.get('staging_escape_audit'), dict)
            or type(receipt.get('revision')) is not int):
        return
    rev_num = receipt['revision']
    live = KIND.live_row(row, operators or ())[0]
    landed = KIND.existing_revisions(live).get(rev_num)
    expected_sha = (receipt.get('acceptance') or {}).get('record_sha256')
    if (landed is None or landed.get('acceptance_state') != 'accepted'
            or (expected_sha is not None and landed.get('sha256') != expected_sha)):
        raise Refusal(
            'Cannot complete accept operation %s: accepted revision %d has not landed on %s; '
            're-run the original interface-apply request with the same operation_id to finish it.'
            % (operation_id, rev_num, row.get('id'))
        )


def apply_native(payload,actor,run,project,operator=False,operators=None,web_coordinator=False,
                 party_check=None,web_service=False,draft_hooks=None):
    prior_repair_authors=()
    prior_staging_audit=None
    prior_excluded_ids=None
    if isinstance(payload,dict) and payload.get('operation')=='accept' and isinstance(payload.get('operation_id'),str):
        op_id=payload['operation_id']
        try:
            core.identifier(op_id)
        except ValueError:
            op_id=None
        if op_id is not None:
            journal=Path(project)/KIND.spec.journal
            if _is_regular_dir(journal):
                receipt_file=core.receipt_path(journal,content_hash({'operation_id':op_id}),KIND.noun)
                try:
                    receipt_file.lstat()
                except FileNotFoundError:
                    has_receipt=False
                else:
                    has_receipt=True
                if has_receipt:
                    prior_doc=core.read_host_json(receipt_file)
                    if (isinstance(prior_doc,dict)
                            and prior_doc.get('status') not in core.RECONCILE_RELEASABLE
                            and 'staging_escape_audit' in prior_doc):
                        stored=prior_doc.get('staging_escape_audit')
                        try:
                            _escape_hatch_audit_note(stored)
                        except (KeyError,TypeError,ValueError):
                            raise Refusal('The stored staging audit on this receipt is malformed; '
                                          'repair it before retrying') from None
                        prior_repair_authors=_recorded_repair_authors(prior_doc)
                        prior_excluded_ids=_excluded_audit_comment_ids(prior_doc)
                        prior_staging_audit=dict(stored)
    result=_core_apply(payload,actor,run,project,operator=operator,operators=operators,
                       web_coordinator=web_coordinator,party_check=party_check,web_service=web_service,
                       draft_hooks=draft_hooks)
    row=KIND.shown(run,[result['native_id']])[0]
    ctx=_CONTEXT.get()
    if ctx is not None and ctx.staging_escape_audit is not None and payload['operation']=='accept':
        audit=prior_staging_audit if prior_staging_audit is not None else ctx.staging_escape_audit
        if prior_repair_authors and prior_excluded_ids is None:
            apply_excluded=frozenset(_matching_audit_comment_ids(row,_escape_hatch_audit_note(audit)))
            apply_extra_authors=()
        else:
            apply_excluded=prior_excluded_ids
            apply_extra_authors=prior_repair_authors
        _ensure_escape_hatch_audit_comment(
            run,result['native_id'],audit,row=row,extra_authors=apply_extra_authors,
            excluded_ids=apply_excluded,
        )
        result['escape_hatch_audit']=dict(audit)
    record=KIND.existing_revisions(KIND.live_row(row,operators or ())[0]).get(result['revision'])
    if record is not None:
        result.update(sha256=record['sha256'],lifecycle=record['state'] if record['acceptance_state']=='accepted' else 'draft',
                      compatibility='compatibility-unverified')
        if 'attribution' in record:
            result['attribution']=record['attribution']
        if payload['operation'] in ('accept','draft'):
            _finish_deprecation(payload,actor,run,project,operators,record)
    return result


def validate_host_payload(payload):
    if not isinstance(payload,dict):
        raise ValueError('interface payload must be an object')
    operation=payload.get('operation')
    if operation=='revise':
        revision=payload.get('revision')
        if type(revision) is int and revision==1:
            raise ValueError('revise writes revision 2 or later; use admin.py interface-apply with operation "draft" for revision 1')
        return KIND.validate_payload(payload,operator=False)
    if operation in keyed_entries.OPERATOR_OPERATIONS:
        return KIND.validate_payload(payload,operator=True)
    raise ValueError('operation must be one of accept, draft, revise')


def apply_host(payload,actor,run,project,operators=None):
    """Configured host operator write path (`admin.py interface-apply`).

    `draft` writes a direct-accepted revision 1 with F3 evidence; `revise` writes
    revision N+1 as a draft attributed to the host operator on behalf of the stored
    defining area; `accept` accepts a reviewed draft revision with F3 evidence.
    """
    if not isinstance(payload,dict):
        raise ValueError('interface payload must be an object')
    if operators is None:
        raise ValueError('apply_host requires an explicit server-side operator allowlist')
    operation=payload.get('operation')
    action='revise an interface' if operation=='revise' else KIND.accept_action
    core.require_configured_operator(actor,operators,action)
    if not _eligible_host_operator(actor,operators):
        raise Refusal('Host interface-apply requires a non-HTTP configured host operator')
    if operation=='revise':
        revision=payload.get('revision')
        if type(revision) is int and revision==1:
            raise ValueError('revise writes revision 2 or later; use admin.py interface-apply with operation "draft" for revision 1')
        ctx=_CONTEXT.get()
        if ctx is None or ctx.host_operator!=actor:
            raise Refusal('Host interface revise needs an authorized host operator context')
        return apply_native(payload,actor,run,project,operator=False,operators=operators)
    if operation in keyed_entries.OPERATOR_OPERATIONS:
        return apply_native(payload,actor,run,project,operator=True,operators=operators)
    raise ValueError('operation must be one of accept, draft, revise')


def reconcile(project,operation_id,actor,reason,disposition,run,issue_id=None,operators=None):
    """Configured-operator recovery; never release the core's completed first leg."""
    from coordination import atomic
    core.require_configured_operator(actor,operators,'reconcile an interface operation')
    path=Path(project)/'.interface-transitions'/(content_hash({'operation_id':operation_id})+'.json')
    plan=validate_transition(core.read_host_json(path)) if path.exists() else None
    if plan is not None and plan['operation_id']!=operation_id:
        raise Refusal('Interface transition receipt identity does not match its path')
    if plan is not None and disposition!='complete':
        raise Refusal('A compound interface transition must be completed, never released or discarded')
    if plan is not None:
        if not isinstance(reason,str) or not reason.strip():
            raise ValueError('A reconciliation reason is required')
        receipt_path=core.receipt_path(Path(project)/'.interface-requests',
            content_hash({'operation_id':operation_id}),KIND.noun)
        receipt=core.read_host_json(receipt_path)
        core.validate_receipt(receipt)
        if receipt.get('status')!='complete' or receipt.get('operation') not in ('accept','draft'):
            raise Refusal('The compound transition requires its matching completed first leg')
        if issue_id is not None and issue_id!=receipt.get('id'):
            raise Refusal('The issue ID must name the completed new-major first leg')
        rows=KIND.shown(run,[receipt['id']])
        live=KIND.live_row(rows[0],operators or ())[0] if len(rows)==1 else None
        first=KIND.existing_revisions(live).get(receipt['revision']) if live is not None else None
        evidence=KIND.live_acceptances(live,operators or ()).get(receipt['revision']) if live is not None else None
        if (first is None or first.get('replaces')!=plan['record']['key'] or evidence is None
                or evidence['record_sha256']!=first['sha256']
                or (receipt.get('acceptance') or {}).get('record_sha256')!=first['sha256']):
            raise Refusal('The completed first leg no longer has its bound live acceptance')
        ctx=_CONTEXT.get()
        if ctx is None:
            raise Refusal('Interface recovery needs current stored authority and program coverage')
        ctx.reconcile_deprecation(first,plan['record'],actor)
        result={'operation_id':operation_id,'status':'complete','id':receipt['id'],
                'reconciled':False,'transition_complete':plan['status']=='complete'}
    else:
        core.identifier(operation_id)
        core.identifier(actor)
        if disposition not in ('failed','released','complete'):
            raise ValueError('Disposition must be failed, released or complete')
        if not isinstance(reason,str) or not reason.strip():
            raise ValueError('A reconciliation reason is required')
        if disposition=='complete' and not issue_id:
            raise ValueError('A complete disposition requires an explicit --issue-id naming the native record to confirm')
        if issue_id is not None and disposition!='complete':
            raise ValueError('An issue ID applies only to a complete disposition')
        if issue_id is not None and (not isinstance(issue_id,str) or not issue_id.strip()):
            raise ValueError('Invalid issue ID')
        receipt_file=core.receipt_path(core.journal_dir(project,KIND.spec.journal),
            content_hash({'operation_id':operation_id}),KIND.noun)
        if not receipt_file.exists():
            raise ValueError('No %s operation receipt exists for that operation ID' % KIND.noun)
        prior_doc=core.read_host_json(receipt_file)
        if not isinstance(prior_doc,dict) or not isinstance(prior_doc.get('status'),str):
            raise ValueError('Malformed %s receipt; inspect before reconciling' % KIND.noun)
        if disposition=='complete' and 'staging_escape_audit' in prior_doc:
            try:
                _escape_hatch_audit_note(prior_doc.get('staging_escape_audit'))
            except (KeyError,TypeError,ValueError):
                raise Refusal('The stored staging audit on this receipt is malformed; '
                              'repair it before reconciling') from None
        # r8-n2 / r9-n2 / r10-n2b (AUTHORITY-670 v2.1 §3, Q3 Option A): after a kill between the
        # 'complete' receipt (from apply OR from core.reconcile) and the native audit comment,
        # record staging_audit_repaired_by on the receipt BEFORE appending the single note under
        # the repairing actor so any later recovery recognises it and writes nothing.
        handled_complete_audit=False
        if (disposition=='complete'
                and prior_doc.get('status')=='complete'
                and isinstance(prior_doc.get('staging_escape_audit'),dict)
                and isinstance(prior_doc['staging_escape_audit'].get('operator'),str)
                and issue_id is not None and prior_doc.get('id')==issue_id):
            rows=KIND.shown(run,[issue_id])
            row=rows[0] if len(rows)==1 else None
            if row is None:
                raise ValueError('Could not confirm native record %s; refusing to complete an unconfirmed receipt'
                                 % issue_id)
            KIND.confirm_anchor(row,operators)
            _confirm_accept_revision_landed(row,prior_doc,operation_id,operators)
            staging_audit=prior_doc['staging_escape_audit']
            note=_escape_hatch_audit_note(staging_audit)
            recorded_authors=_recorded_repair_authors(prior_doc)
            allowed_recorded={staging_audit['operator'],*recorded_authors}
            has_repaired_by=isinstance(prior_doc.get('staging_audit_repaired_by'),str) and bool(prior_doc['staging_audit_repaired_by'])
            excluded_ids=_excluded_audit_comment_ids(prior_doc)
            if recorded_authors and excluded_ids is None:
                # Old-shape takeover or core-reconcile receipt without excluded comment IDs:
                # fail closed so no comment predating the receipt is certified; dispatch a fresh note.
                has_recorded=False
            else:
                has_recorded=_has_escape_hatch_audit_comment(
                    row,note,allowed_recorded,excluded_ids=excluded_ids,
                )
            if has_recorded:
                if not prior_doc.get('reconciliation') or has_repaired_by:
                    handled_complete_audit=True
                    result={'operation_id':operation_id,'status':'complete','reconciled':False,
                            'already':True,'id':issue_id,'escape_hatch_audit':dict(staging_audit)}
                    if prior_doc.get('reconciliation'):
                        result['reconciliation']=prior_doc['reconciliation']
            elif not recorded_authors and _has_escape_hatch_audit_comment(row,note,{actor}):
                # Legacy/pre-r11 recovery (r11-n1: applies ONLY when no repairer is recorded):
                # actor's note landed before staging_audit_repaired_by
                # was persisted; persist the repair author without duplicating the note.
                updated=dict(prior_doc,staging_audit_repaired_by=actor,
                             staging_audit_excluded_comment_ids=_matching_audit_comment_ids(row,note,exclude_author=actor))
                atomic(receipt_file,updated)
                handled_complete_audit=True
                result={'operation_id':operation_id,'status':'complete','reconciled':False,
                        'already':True,'id':issue_id,'escape_hatch_audit':dict(staging_audit)}
                if prior_doc.get('reconciliation'):
                    result['reconciliation']=prior_doc['reconciliation']
            else:
                current_matching=_matching_audit_comment_ids(row,note)
                if prior_doc.get('staging_audit_repaired_by')!=actor or excluded_ids is None:
                    prior_raw=prior_doc['staging_audit_excluded_comment_ids'] if excluded_ids is not None else ()
                    merged_excluded=list(dict.fromkeys([*prior_raw,*current_matching]))
                    updated=dict(prior_doc,staging_audit_repaired_by=actor,
                                 staging_audit_excluded_comment_ids=merged_excluded)
                    atomic(receipt_file,updated)
                    active_excluded=frozenset(merged_excluded)
                else:
                    active_excluded=excluded_ids
                # Option A (r11-n1 / r12-cbb-n1): never certify an unrecorded or pre-handoff
                # comment as actor's own; pass author=None and active_excluded so only a
                # non-excluded note by a recorded author can suppress dispatch.
                _ensure_escape_hatch_audit_comment(
                    run,issue_id,staging_audit,row=row,author=None,
                    extra_authors=recorded_authors,excluded_ids=active_excluded,
                )
                handled_complete_audit=True
                result={'operation_id':operation_id,'status':'complete','reconciled':True,
                        'already':False,'id':issue_id,'escape_hatch_audit':dict(staging_audit)}
                if prior_doc.get('reconciliation'):
                    result['reconciliation']=prior_doc['reconciliation']
        if not handled_complete_audit:
            def _confirm_interface(row):
                KIND.confirm_anchor(row,operators)
                _confirm_accept_revision_landed(row,prior_doc,operation_id,operators)
                if disposition=='complete' and isinstance(prior_doc.get('staging_escape_audit'),dict):
                    note=_escape_hatch_audit_note(prior_doc['staging_escape_audit'])
                    _RECONCILE_EXCLUDED_IDS.set(_matching_audit_comment_ids(row,note))
            token=_RECONCILE_EXCLUDED_IDS.set(None)
            try:
                result=core.reconcile(project,operation_id,actor,reason,disposition,run,KIND.spec,
                                      issue_id=issue_id,confirm=_confirm_interface)
            finally:
                _RECONCILE_EXCLUDED_IDS.reset(token)
            if disposition=='complete' and result.get('status')=='complete':
                # r6-4 / r8-s1: carry staging_escape_audit through reconcile and ensure its
                # operator-authored native audit comment is written idempotently on the confirmed anchor.
                if receipt_file.exists():
                    rec_doc=core.read_host_json(receipt_file)
                    staging_audit=rec_doc.get('staging_escape_audit')
                    target_id=result.get('id') or issue_id
                    if isinstance(staging_audit,dict) and target_id:
                        _ensure_escape_hatch_audit_comment(
                            run,target_id,staging_audit,author=actor,
                            extra_authors=_recorded_repair_authors(rec_doc),
                            excluded_ids=_excluded_audit_comment_ids(rec_doc),
                        )
                        result['escape_hatch_audit']=dict(staging_audit)
    if plan is not None and plan['status']!='complete':
        require_breaking_writes(plan['record'])
        old=KIND.parse_acceptance(plan['evidence'])
        bound=core.bind_acceptance(old['decision'],plan['record'])
        _,body=KIND.acceptance_evidence(bound,plan['id'],plan['revision'],plan['record'],actor)
        plan.update(actor=actor,evidence=body)
        atomic(path,plan,mode=0o600)
        audit='Interface deprecation recovery %s explicitly re-attested by %s: %s' % (operation_id,actor,reason)
        current=KIND.shown(run,[plan['id']])[0]
        if not any(c.get('text')==audit and c.get('author')==actor for c in current.get('comments',[]) if isinstance(c,dict)):
            run(['comments','add',plan['id'],audit,'--json'])
        resume_transition(path,plan,run,operators)
        result['transition_complete']=True
    return result


def help_payload():
    return {'command':'interface','usage':'interface list [--offset N --limit N] | get KEY | propose|revise --file FILE',
            'limits':{'page':PAGE_MAX,'areas':AREA_MAX,'capability_interfaces':MAX_INTERFACES},
            'writes':'Web propose/revise require authenticated web authority and a program coordinator accepts; configured host operators use admin.py interface-apply for draft (revision 1), revise (draft revision N+1 on the defining area\'s behalf) or accept.',
            'retirement':'Revise only state to retired and accept with a complete, consumer-free view.',
            'compatibility':'Configured verifier checks pinned JSON Schema/OpenAPI sources within a bounded subset; unsupported, untrusted or stale evidence remains compatibility-unverified.'}
