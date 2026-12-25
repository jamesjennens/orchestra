"""Agent scores: per-lane and per-model measures over the review records a project already has (kittrial-5bb.650.4).

Library only: ``work``, ``http_service`` and ``endpoint`` import it, nothing runs it. Every number is a
FOLD over comments that are already stored, in native order, read tolerantly: a record that does not
parse or names another task is skipped and counted, never raised, so one bad comment cannot fail a
board read. Nothing here writes a review record; the only writes are the two score records
(``score-assessment-v1`` and ``score-assessment-void-v1``) through :func:`execute_assessment` and
:func:`execute_void`, and the generation-keyed cache file through the ``read_cache`` discipline.

Shapes (every key is always present, so a consumer never branches on absence):

- ``by_lane``: one row per actor with a contribution, a review record, an overdue wait against them
  or a stalled nudge - ``rounds``, ``builder_findings``, ``reviewer_findings``, ``honest_totals``,
  ``turnaround``, ``stalls``.
- ``by_lane_model``: the same measures per ``(actor, model)`` under the model attribution below, with
  ``harness`` and ``model_first_seen_date`` (PM addition a) and ``model_sources``.
- ``by_model``: the same measures per model across actors, with ``harnesses`` and ``actor_count``.

Model attribution for one comment, in precedence order: a ``review-model-v1`` record naming the
comment (source ``event``); the agent registry's ``model_history`` entry in force at the comment's
time (``agent-history``); the agent's current model when the comment predates the history or its
time is unreadable (``agent-current``); otherwise ``unspecified``. A score attaches to the model that
wrote the comment, so a lane that switches models mid-timeline is measured under both.

Honesty invariant (PM addition b): a contribution without an effective claim assessment and without a
verified/failed attestation is UNASSESSED - it is never defaulted to "claims held". An assessment is
effective when it is not the subject's own, not voided by its assessor or a coordinator, and not
superseded by a later assessment of the same assessor; the newest effective one is the reading.
``claims_did_not_match`` counts the refuted claims of effective assessments by kind, failed
attestations, and inline ``claim_mismatch`` tags on request-changes items.

A void's validity (kittrial-5bb.669): a void by the assessor's own hand stands on that. A void by
STANDING - an account's role, an agent's coordinator grant, a server-side operator - is written with
the authority evidence of the moment it is made (``void_authority``: the kind of grant, its holder,
the credential a grant was judged through, the project, the time) and counts for as long as that
evidence is valid on its face and names the record's own author. A grant taken back, an account
lowered or disabled, or a key that lapses, expires or is rotated changes no score, and a new key
restores nothing: key lifetimes never move scores. A void written before the model carries no
evidence and is judged live against ``coordinators``, as it was. The one exception is compromise: a
credential revoked AS COMPROMISED states the time, and the voids made with it after that time are
LISTED (``listed_voids``) for review - the listing moves no score, and one is reversed only by an
explicit, recorded operator void of the void record (``admin.py void-record``), read under
``operators``, never automatically.

Rounds: a supersedes revision chain on one contribution is ONE delivery (one round per non-withdrawn
contribution); a ``follows`` delivery and a contribution written after a withdrawal each start a new
delivery, so follow-on work and withdrawn drafts never inflate revision rounds.

Stalls: an overdue wait declared on somebody else counts against the lane it names, never against the
lane declaring it; ``own_move_stalls_total`` holds only the faults of the lane's own move.
"""
import hashlib
import json
import math
import os
import re
import statistics
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fault_clear
import lane_state
import read_cache
import recovery
import record_json
import review_recommendations
import review_workflow
from http_authority import http_actor_id
from lanes import moment
from requirements import canonical_bytes
# The record kinds this module reads and writes are reserved prefixes, so the reserved-comment guard
# refuses them as raw comments (reserved_comments.py); re-exported for the callers' convenience.
from reserved_comments import LANE_STATE_PREFIX, REVIEW_MODEL_PREFIX, SCORE_ASSESSMENT_PREFIX, SCORE_ASSESSMENT_VOID_PREFIX  # noqa: F401

CACHE_FILE = 'scores-v1.json'
SCHEMA_VERSION = 1
#: What an assessment scores: the author of a contribution, or the author of a review record.
SUBJECT_ROLES = ('builder', 'reviewer')
#: The kinds a refuted claim may carry; anything else on a stored record reads as ``other``.
MISMATCH_KINDS = ('test-claim', 'citation', 'scope', 'repro', 'other')
#: The by-kind bucket a failed verifier attestation lands in.
ATTEST_FAILED_KIND = 'attest-failed'
CLAIMS_MAX = 50
REFUTED_ITEMS_MAX = 10
NOTE_LIMIT = 240
MODEL_LIMIT = 120
DAYS_MAX = 365
UNSPECIFIED = 'unspecified'
SOURCES = ('event', 'agent-history', 'agent-current', UNSPECIFIED)
#: The review records a review-model record may name.
REVIEW_OPERATIONS = ('contribute', 'request-changes', 'approve', 'recommend')
#: The records that decide a contribution; with ``recommend`` they are the reviewer work counted.
DECISION_OPERATIONS = ('request-changes', 'approve')
#: The reviewer-findings counter each completed review kind increments.
COUNT_FIELDS = {'approve': 'approve_count', 'recommend': 'recommend_count'}
ASSESSMENT_OPERATION = 'record-claim-check'
VOID_OPERATION = 'void-claim-check'
REVIEW_MODEL_OPERATION = 'record-review-model'
ASSESSMENT_FIELDS = frozenset({'schema_version', 'operation', 'operation_id', 'task', 'subject_actor',
                               'subject_comment_id', 'subject_role', 'claims_held', 'claims_refuted'})
ASSESSMENT_OPTIONAL = frozenset({'refuted_items', 'subject_model', 'assessor_model', 'supersedes'})
REFUTED_ITEM_FIELDS = frozenset({'id', 'kind', 'note'})
VOID_FIELDS = frozenset({'schema_version', 'operation', 'operation_id', 'task', 'target_comment_id', 'reason'})
#: The authority evidence a void by standing is stored with, under one key the caller never sends
#: (kittrial-5bb.669): ``role`` is an account's standing in a project, ``agent-grant`` a coordinator
#: grant an agent holds through one credential, ``operator`` a server-side operator on the host.
VOID_AUTHORITY_FIELD = 'authority'
VOID_AUTHORITY_FIELDS = frozenset({'kind', 'holder', 'credential_id', 'project', 'time'})
VOID_AUTHORITY_KINDS = ('role', 'agent-grant', 'agent-self', 'operator')
VOID_REVERSED_KIND = 'score-assessment-void'
REVIEW_MODEL_FIELDS = frozenset({'schema_version', 'operation', 'operation_id', 'task', 'target_comment_id',
                                 'review_operation', 'declared_model'})
#: The score fields a review payload may piggyback (stripped before ``review_workflow.validate``).
SCORE_TOP_FIELDS = ('claims_held', 'claims_refuted', 'refuted_items', 'subject_model', 'assessor_model')
CLAIM_TAG = 'claim_mismatch'
#: Optional field on a review payload naming the harness that wrote it.
DECLARED_TOOL = 'declared_tool'
CACHE_FORMAT = 2
CACHE_KIND = 'scores-v1'
#: How long after it was computed a cached report answers. The rolling window moves with time
#: alone (a delivery ages out of it), so a file is reused only inside this bound whatever the
#: tracker's generation says; format 2 files carry ``computed_at`` for that check.
SCORES_CACHE_TIME_BUCKET_SECONDS = 60
#: The parts of the authority document every request rewrites (a session's or a credential's
#: last use, an agent's last seen, the audit trail). They are inputs of no score, so a change
#: in them alone keeps a cached report valid; every other part is an input of the context key.
VOLATILE_STATE_KEYS = ('sessions', 'credentials', 'credential_tokens', 'reset_tokens', 'audit', 'canonical',
                       'cursor_key')
VOLATILE_AGENT_KEYS = ('last_seen_at',)
VOLATILE_USER_KEYS = ('password',)
TURNAROUND = ('delivery_to_verdict', 'delivery_to_recommend', 'verdict_to_respond', 'verdict_to_next_round')
#: The nudge reason that marks a lane stalled at its own prompt (nudges.py).
STALLED_NUDGE = 'stalled-at-prompt'

_FAMILY_VERSIONED = re.compile(r'([a-z]+)\d+\.\d+')
_FAMILY_NUMBERED = re.compile(r'[a-z]+\d+')

_Attribution = namedtuple('_Attribution', ('model', 'source', 'harness', 'first_seen'))
_UNSPECIFIED = _Attribution(UNSPECIFIED, UNSPECIFIED, UNSPECIFIED, None)


class ScoresBudgetExceeded(ValueError):
    """The read ran out of its work budget before every task was folded.

    Raised before any partial result is returned or cached: the caller answers that the
    project was not read within its budget instead of a report that is silently short.
    """


def budget_spent(deadline):
    """Whether a read due at ``deadline`` (a ``time.monotonic()`` moment, or ``None``) has run out.

    The budget is gone AT the deadline, not only after it: a clock that answers the same
    moment twice (Windows ticks every ~15 ms) must not let a spent budget through. Every
    check of a read's ONE deadline asks this (before the fold, after it, before a cache hit
    is served and before the cache is written); the deadline itself is computed once, before
    anything is materialized (Slice 1 r2 review, item 4).
    """
    return deadline is not None and time.monotonic() >= deadline


def model_key(raw):
    """A model (or harness) label as one comparable key: printable characters, single spaces, lowercase.

    Anything that is not a non-blank string is ``unspecified``; nothing is guessed from a blank.
    """
    if not isinstance(raw, str):
        return UNSPECIFIED
    cleaned = ' '.join(''.join(ch for ch in raw if ch.isprintable()).split()).lower()
    return cleaned[:MODEL_LIMIT] or UNSPECIFIED


def model_family(norm):
    """The family prefix of a normalised model name: the vendor series the version numbers hang off.

    ``glm-5.3-flash`` and ``glm-5.4`` are both ``glm``; ``claude-opus-5-5`` is ``claude-opus`` and
    ``claude-sonnet-4-6`` is ``claude-sonnet``; ``qwen2.5-coder`` and ``gpt-5.4-codex`` drop the
    version; ``o3-mini`` keeps its number because the number IS the name; ``deepseek-r1`` stops at
    the revision token. Purely alphabetic tokens extend the family until one carries a digit.
    """
    if norm == UNSPECIFIED:
        return UNSPECIFIED
    tokens = norm.rsplit('/', 1)[-1].split('-')
    versioned = _FAMILY_VERSIONED.match(tokens[0])
    if versioned:
        return versioned.group(1)
    if _FAMILY_NUMBERED.fullmatch(tokens[0]):
        return tokens[0]
    letters = re.match(r'[a-z]+', tokens[0])
    if not letters:
        return UNSPECIFIED
    parts = [letters.group(0)]
    for token in tokens[1:]:
        if not token.isalpha():
            break
        parts.append(token)
    return '-'.join(parts)


# ----------------------------------------------------------------------------------------------
# Record validation and bodies (the write side)
# ----------------------------------------------------------------------------------------------

def _count(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= CLAIMS_MAX:
        raise ValueError('Invalid score assessment: %s must be an integer 0..%d' % (name, CLAIMS_MAX))


def _label(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > MODEL_LIMIT:
        raise ValueError('Invalid score record: %s must be a label of at most %d characters' % (name, MODEL_LIMIT))
    review_workflow.plain_text(value, name)


def validate_assessment(payload, task):
    """Refuse a malformed ``score-assessment-v1`` payload before anything is written."""
    if not isinstance(payload, dict):
        raise ValueError('Invalid score assessment: not an object')
    fields = frozenset(payload)
    if not ASSESSMENT_FIELDS <= fields or fields - ASSESSMENT_FIELDS - ASSESSMENT_OPTIONAL:
        raise ValueError('Invalid score assessment fields')
    if payload['schema_version'] != SCHEMA_VERSION or payload['operation'] != ASSESSMENT_OPERATION:
        raise ValueError('Invalid score assessment: schema_version or operation')
    if payload['task'] != task:
        raise ValueError('Invalid score assessment: it names task %s, not %s' % (payload['task'], task))
    review_workflow.identity(payload['operation_id'])
    review_workflow.reviewer(payload['subject_actor'])
    review_workflow.identity(payload['subject_comment_id'])
    if payload['subject_role'] not in SUBJECT_ROLES:
        raise ValueError('Invalid score assessment: subject_role must be one of %s' % (SUBJECT_ROLES,))
    _count(payload['claims_held'], 'claims_held')
    _count(payload['claims_refuted'], 'claims_refuted')
    items = payload.get('refuted_items')
    if items is not None:
        if not isinstance(items, list) or len(items) > REFUTED_ITEMS_MAX:
            raise ValueError('Invalid score assessment: refuted_items must be a list of at most %d items'
                             % REFUTED_ITEMS_MAX)
        if len(items) > payload['claims_refuted']:
            raise ValueError('Invalid score assessment: more refuted items than refuted claims')
        for item in items:
            if not isinstance(item, dict) or not {'id', 'kind'} <= frozenset(item) \
                    or frozenset(item) - REFUTED_ITEM_FIELDS:
                raise ValueError('Invalid score assessment: a refuted item is id, kind and an optional note')
            review_workflow.identity(item['id'])
            if item['kind'] not in MISMATCH_KINDS:
                raise ValueError('Invalid score assessment: refuted kind must be one of %s' % (MISMATCH_KINDS,))
            if 'note' in item:
                review_workflow.text(item['note'], 'refuted note', NOTE_LIMIT)
                review_workflow.plain_text(item['note'], 'refuted note')
    for name in ('subject_model', 'assessor_model'):
        if name in payload:
            _label(payload[name], name)
    if payload.get('supersedes') is not None:
        review_workflow.identity(payload['supersedes'])


def validate_void(payload, task):
    """Refuse a malformed ``score-assessment-void-v1`` payload before anything is written."""
    if not isinstance(payload, dict) or frozenset(payload) != VOID_FIELDS:
        raise ValueError('Invalid score void fields')
    if payload['schema_version'] != SCHEMA_VERSION or payload['operation'] != VOID_OPERATION:
        raise ValueError('Invalid score void: schema_version or operation')
    if payload['task'] != task:
        raise ValueError('Invalid score void: it names task %s, not %s' % (payload['task'], task))
    review_workflow.identity(payload['operation_id'])
    review_workflow.identity(payload['target_comment_id'])
    review_workflow.text(payload['reason'], 'reason', NOTE_LIMIT)
    review_workflow.plain_text(payload['reason'], 'reason')


def validate_void_authority(evidence):
    """Refuse authority evidence that is not exact (kittrial-5bb.669): an unknown kind, a blank
    holder, a grant that names no credential, a role or an operator that names one, a standing in
    no project, a time that does not read as a moment. ``ValueError`` names what is wrong."""
    if not isinstance(evidence, dict) or frozenset(evidence) != VOID_AUTHORITY_FIELDS:
        raise ValueError('Invalid score void authority fields')
    if evidence['kind'] not in VOID_AUTHORITY_KINDS:
        raise ValueError('Invalid score void authority kind')
    if not isinstance(evidence['holder'], str) or not evidence['holder'].strip():
        raise ValueError('Invalid score void authority holder')
    if evidence['kind'] in ('agent-grant', 'agent-self'):
        if not isinstance(evidence['credential_id'], str) or not evidence['credential_id'].strip():
            raise ValueError('An agent grant stands through one credential: the evidence names none')
    elif evidence['credential_id'] is not None:
        raise ValueError('Only an agent grant stands through a credential')
    if not isinstance(evidence['project'], str) or not evidence['project'].strip():
        raise ValueError('A standing is held in a project: the evidence names none')
    if moment(evidence['time']) is None:
        raise ValueError('Invalid score void authority time')


def void_authority(kind, holder, *, credential_id=None, project=None, at=None):
    """The authority evidence of a void by standing (kittrial-5bb.669), as the writer stores it.

    ``kind`` is ``'role'`` (``holder`` is an account whose live role in ``project`` carries
    ``coordinate``), ``'agent-grant'`` (``holder`` is an agent whose coordinator grant in
    ``project`` is in effect, judged through the credential ``credential_id``) or ``'operator'``
    (``holder`` is a server-side operator of the host, for the host route and the CLI). ``at`` is
    the moment the standing was judged on: an aware ``datetime``, its ISO-8601 text, or a POSIX
    timestamp. The fold reads the evidence as it stands and never asks the live authority again, so
    it must be exact: anything malformed raises ``ValueError`` here, before anything is written.
    """
    if isinstance(at, datetime):
        at = at.astimezone(timezone.utc) if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
    elif isinstance(at, (int, float)) and not isinstance(at, bool):
        at = datetime.fromtimestamp(at, tz=timezone.utc)
    elif isinstance(at, str):
        parsed = moment(at)
        if parsed is None:
            raise ValueError('Invalid score void authority time')
        at = parsed
    if isinstance(at, datetime):
        at = at.strftime('%Y-%m-%dT%H:%M:%S.%fZ') if at.microsecond else at.strftime('%Y-%m-%dT%H:%M:%SZ')
    evidence = {'kind': kind, 'holder': holder, 'credential_id': credential_id, 'project': project, 'time': at}
    validate_void_authority(evidence)
    return evidence


def _evidence_names(evidence, author):
    """Whether authority evidence names ``author`` as its holder: an agent's grant is the agent's
    own (a party's key); a role or an operator's is an account's (the standing key, which keeps a
    worker label, so ``usr_.../worker1`` never stands as the account)."""
    if evidence['kind'] in ('agent-grant', 'agent-self'):
        return _key(evidence['holder']) == _key(author)
    return _standing_key(evidence['holder']) == _standing_key(author)


def operator_authority(actor, operators, project, at=None):
    """The authority evidence of a void by a host operator's own standing (kittrial-5bb.669), for
    the host route and the CLI, or ``None`` when ``actor`` is on no operator list.

    ``operators`` is the host's allowlist as ``recovery.records`` reads it. A caller not on it has
    no standing here, and the write is refused as every void by standing without evidence is.
    """
    keys = {_standing_key(name) for name in (operators or ()) if isinstance(name, str)}
    if not isinstance(actor, str) or _standing_key(actor) not in keys:
        return None
    return void_authority('operator', actor, project=project, at=at)


def validate_review_model(payload, task):
    """Refuse a malformed ``review-model-v1`` payload before anything is written."""
    if not isinstance(payload, dict):
        raise ValueError('Invalid review model record: not an object')
    fields = frozenset(payload)
    if not REVIEW_MODEL_FIELDS <= fields or fields - REVIEW_MODEL_FIELDS - {DECLARED_TOOL}:
        raise ValueError('Invalid review model record fields')
    if payload['schema_version'] != SCHEMA_VERSION or payload['operation'] != REVIEW_MODEL_OPERATION:
        raise ValueError('Invalid review model record: schema_version or operation')
    if payload['task'] != task:
        raise ValueError('Invalid review model record: it names task %s, not %s' % (payload['task'], task))
    review_workflow.identity(payload['operation_id'])
    review_workflow.identity(payload['target_comment_id'])
    if payload['review_operation'] not in REVIEW_OPERATIONS:
        raise ValueError('Invalid review model record: review_operation must be one of %s' % (REVIEW_OPERATIONS,))
    _label(payload['declared_model'], 'declared_model')
    if DECLARED_TOOL in payload:
        _label(payload[DECLARED_TOOL], DECLARED_TOOL)


def review_model_body(payload):
    """The exact native comment text for one review-model record."""
    return REVIEW_MODEL_PREFIX + canonical_bytes(payload).decode('utf-8')


def derived_operation_id(operation_id, suffix):
    """A deterministic, bounded operation id derived from a review's ``operation_id`` and a short suffix."""
    base = str(operation_id or '').strip()
    candidate = '%s-%s' % (base, suffix) if base else suffix
    if len(candidate) <= 64:
        try:
            review_workflow.identity(candidate)
            return candidate
        except ValueError:
            pass
    digest = hashlib.sha256(('%s:%s' % (base, suffix)).encode('utf-8')).hexdigest()[:32]
    return 'score-%s-%s' % (suffix, digest)


def piggyback_assessment_payload(payload, task, subject_comment_id, subject_actor, operation_id, *,
                                 assessor_model=None):
    """Build and validate a ``score-assessment-v1`` payload piggybacked on a review, or ``None``.

    Returns ``None`` when the review payload carries neither top-level score fields nor any
    truthy ``claim_mismatch`` finding tag. Raises ``ValueError`` before any write if any supplied
    score field is malformed (e.g. negative counts, non-integer counts, bad refuted_items).
    """
    if not isinstance(payload, dict):
        return None
    has_top = any(key in payload and payload[key] is not None for key in SCORE_TOP_FIELDS)
    tagged = []
    if isinstance(payload.get('items'), list):
        for item in payload['items']:
            if isinstance(item, dict) and CLAIM_TAG in item:
                tag = item[CLAIM_TAG]
                if tag is not None and tag is not False:
                    kind = tag if isinstance(tag, str) and tag in MISMATCH_KINDS else 'other'
                    tagged.append({'id': item.get('id'), 'kind': kind})
    if not has_top and not tagged:
        return None
    raw_held = payload.get('claims_held')
    if raw_held is None:
        held = 0
    else:
        _count(raw_held, 'claims_held')
        held = raw_held
    raw_refuted = payload.get('claims_refuted')
    if raw_refuted is None:
        explicit_refuted = 0
    else:
        _count(raw_refuted, 'claims_refuted')
        explicit_refuted = raw_refuted
    explicit_items = payload.get('refuted_items')
    if explicit_items is not None:
        if not isinstance(explicit_items, list):
            raise ValueError('Invalid score assessment: refuted_items must be a list')
        merged_items = list(explicit_items)
        seen_ids = {item.get('id') for item in merged_items if isinstance(item, dict) and item.get('id')}
        for entry in tagged:
            if entry.get('id') not in seen_ids:
                merged_items.append(entry)
    else:
        merged_items = list(tagged) if tagged else None
    refuted = max(explicit_refuted, len(merged_items) if merged_items else 0)
    record = {
        'schema_version': SCHEMA_VERSION,
        'operation': ASSESSMENT_OPERATION,
        'operation_id': derived_operation_id(operation_id, 'assess'),
        'task': task,
        'subject_actor': subject_actor,
        'subject_comment_id': subject_comment_id,
        'subject_role': 'builder',
        'claims_held': held,
        'claims_refuted': refuted,
    }
    if merged_items:
        record['refuted_items'] = merged_items
    if payload.get('subject_model') is not None:
        record['subject_model'] = payload['subject_model']
    eff_assessor_model = payload.get('assessor_model')
    if eff_assessor_model is None and assessor_model is not None:
        eff_assessor_model = assessor_model
    if eff_assessor_model is not None:
        record['assessor_model'] = eff_assessor_model
    validate_assessment(record, task)
    return record


def review_model_payload(task, target_comment_id, review_operation, declared_model, operation_id, *,
                         declared_tool=None):
    """Build and validate one ``review-model-v1`` sibling payload."""
    record = {
        'schema_version': SCHEMA_VERSION,
        'operation': REVIEW_MODEL_OPERATION,
        'operation_id': derived_operation_id(operation_id, 'model'),
        'task': task,
        'target_comment_id': target_comment_id,
        'review_operation': review_operation,
        'declared_model': declared_model,
    }
    if declared_tool is not None:
        record[DECLARED_TOOL] = declared_tool
    validate_review_model(record, task)
    return record


def execute_review_model(rows, task, actor, payload, run):
    """Write one ``review-model-v1`` comment idempotently (standards-independent model capture)."""
    what = 'Review model record'
    validate_review_model(payload, task)
    issue = _task_issue(rows, task, what)
    body = canonical_bytes(payload)
    reconciled = _retry(issue, 'review-model', payload['operation_id'], actor, body, what)
    if reconciled is not None:
        return reconciled
    return dict(_write(run, task, REVIEW_MODEL_PREFIX, body), operation_id=payload['operation_id'])


def strip_score_fields(payload):
    """``(cleaned, extracted)``: the score fields a review payload piggybacked, lifted out of it.

    ``cleaned`` is the same payload without ``claims_held``, ``claims_refuted``, ``refuted_items``,
    ``subject_model``, ``assessor_model`` and without ``claim_mismatch`` on any item, so the legacy
    validator accepts it unchanged. ``extracted`` is ``{'claims_held': int | None, 'claims_refuted': int,
    'refuted_items': [{'id', 'kind'}]}``: a tag that names a valid kind keeps it, any other truthy
    tag (``True``, a free-text reason) reads as ``other``. A non-dict payload passes through with
    nothing extracted.
    """
    extracted = {'claims_held': None, 'claims_refuted': 0, 'refuted_items': []}
    if not isinstance(payload, dict):
        return payload, extracted
    cleaned = {key: value for key, value in payload.items() if key not in SCORE_TOP_FIELDS}
    held = payload.get('claims_held')
    if isinstance(held, int) and not isinstance(held, bool) and held >= 0:
        extracted['claims_held'] = held
    explicit = payload.get('claims_refuted')
    explicit = explicit if isinstance(explicit, int) and not isinstance(explicit, bool) and explicit >= 0 else 0
    if isinstance(payload.get('items'), list):
        items = []
        for item in payload['items']:
            if isinstance(item, dict) and CLAIM_TAG in item:
                tag = item[CLAIM_TAG]
                if tag is not None and tag is not False:
                    kind = tag if isinstance(tag, str) and tag in MISMATCH_KINDS else 'other'
                    extracted['refuted_items'].append({'id': item.get('id'), 'kind': kind})
                item = {key: value for key, value in item.items() if key != CLAIM_TAG}
            items.append(item)
        cleaned['items'] = items
    extracted['claims_refuted'] = max(explicit, len(extracted['refuted_items']))
    return cleaned, extracted


# ----------------------------------------------------------------------------------------------
# Record execution (the only comment writes)
# ----------------------------------------------------------------------------------------------

class ScorePermissionError(ValueError):
    """Authorization refusal on a score write (self/same-party assessment or unauthorized void)."""


def _loads(raw):
    try:
        value = record_json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _classify(text):
    """``(kind, payload)`` for one comment body; ``(None, None)`` when it is no score record.

    Kinds: ``review``, ``recommend``, ``assessment``, ``void``, ``review-model``, ``lane-state``,
    ``fault-clear``. A body that carries a record prefix but does not parse to an object reads as
    ``(kind, None)``: the caller counts it malformed and moves on.
    """
    if not isinstance(text, str):
        return None, None
    for kind, prefix in (('review', review_workflow.PREFIX), ('recommend', review_recommendations.PREFIX),
                         ('assessment', SCORE_ASSESSMENT_PREFIX), ('void', SCORE_ASSESSMENT_VOID_PREFIX),
                         ('review-model', REVIEW_MODEL_PREFIX)):
        if text.startswith(prefix):
            return kind, _loads(text[len(prefix):])
    if lane_state.is_record(text):
        return 'lane-state', lane_state.parse(text)
    if text.startswith(fault_clear.PREFIX):
        try:
            return 'fault-clear', fault_clear.parse_text(text)
        except ValueError:
            return 'fault-clear', None
    return None, None


def _task_issue(rows, task, what):
    """The one task row an operation names, its comments as dicts; ``ValueError`` otherwise."""
    matches = [row for row in rows if isinstance(row, dict) and not row.get('malformed')
               and str(row.get('id')) == task and row.get('issue_type') in (None, 'task')]
    if len(matches) != 1:
        raise ValueError('%s refused: %s is not exactly one task row; nothing was written.' % (what, task))
    return dict(matches[0], comments=[c for c in (matches[0].get('comments') or []) if isinstance(c, dict)])


def _retry(issue, kind, operation_id, actor, body, what, stored_view=None):
    """The reconciled answer for an exact retry, ``None`` when the operation id is new.

    The same operation id with a different payload or actor is refused: one operation id names one
    record, so a retry can never rewrite what an earlier request stored. ``stored_view`` maps a
    stored payload to what the caller's ``body`` is compared with (a void's stored authority
    evidence is the kit's, not the caller's: kittrial-5bb.669).
    """
    for comment in issue['comments']:
        found, stored = _classify(comment.get('text'))
        if found != kind or not isinstance(stored, dict) or stored.get('operation_id') != operation_id:
            continue
        same_author = review_workflow.author_key(comment.get('author')) == review_workflow.author_key(actor)
        try:
            comparable = stored_view(stored) if stored_view is not None else stored
            same_body = canonical_bytes(comparable) == body
        except (TypeError, ValueError):
            same_body = False
        if same_author and same_body:
            return dict(comment_id=str(comment.get('id')), reconciled=True, task=stored.get('task'),
                        operation_id=operation_id)
        raise ValueError('%s refused: Operation ID %s already names a different %s or actor; nothing was written.'
                         % (what, operation_id, kind))
    return None


def _write(run, task, prefix, body):
    result = json.loads(run(['comments', 'add', task, prefix + body.decode('utf-8'), '--json']))
    return dict(comment_id=str(result['id']), reconciled=False, created_at=result.get('created_at'), task=task)


def execute_assessment(rows, task, actor, payload, run, independent_check=None, owners=None):
    """Write one ``score-assessment-v1`` comment, after every refusal that must precede a write.

    Refusals, in order: a malformed payload; no such task row; no such subject comment of the kind the
    payload's ``subject_role`` scores; ``subject_actor`` is not that comment's author; the assessor IS
    the subject (nobody scores their own work); the assessor and the subject are the same party - by
    ``independent_check(actor, subject_author)`` when given, else ``review_workflow.same_party``. An
    exact retry (same operation id, payload and actor) reconciles to the stored comment id; the same
    operation id with a different payload or actor is refused.
    """
    what = 'Score assessment'
    validate_assessment(payload, task)
    issue = _task_issue(rows, task, what)
    subject = _subject(issue, payload, what)
    subject_author = str(subject.get('author') or '')
    if review_workflow.author_key(payload['subject_actor']) != review_workflow.author_key(subject_author):
        raise ValueError('%s refused: %s is not the author of comment %s on %s; nothing was written.'
                         % (what, review_workflow.named_rule_actor(payload['subject_actor']),
                            payload['subject_comment_id'], task))
    if review_workflow.author_key(actor) == review_workflow.author_key(subject_author):
        raise ScorePermissionError('Nobody scores their own work: %s authored %s on %s; nothing was written.'
                                   % (review_workflow.named_rule_actor(actor), payload['subject_comment_id'], task))
    if independent_check is not None:
        independent = independent_check(actor, subject_author)
    else:
        independent = not review_workflow.same_party(actor, subject_author, owners)
    if not independent:
        raise ScorePermissionError('%s refused: the assessor and the author of %s are the same party (one owner or one '
                                   'name); an independent reviewer records the claim check; nothing was written.'
                                   % (what, payload['subject_comment_id']))
    body = canonical_bytes(payload)
    again = _retry(issue, 'assessment', payload['operation_id'], actor, body, what)
    if again is not None:
        return dict(again, subject_actor=payload['subject_actor'], subject_comment_id=payload['subject_comment_id'])
    answer = _write(run, task, SCORE_ASSESSMENT_PREFIX, body)
    return dict(answer, subject_actor=payload['subject_actor'], subject_comment_id=payload['subject_comment_id'],
                operation_id=payload['operation_id'])


def _subject(issue, payload, what):
    """The comment an assessment names, when it is the kind of record its ``subject_role`` scores."""
    wanted = payload['subject_role']
    for comment in issue['comments']:
        if str(comment.get('id')) != payload['subject_comment_id']:
            continue
        kind, stored = _classify(comment.get('text'))
        if kind == 'review' and isinstance(stored, dict):
            fits = stored.get('operation') == 'contribute' if wanted == 'builder' \
                else stored.get('operation') in DECISION_OPERATIONS
        else:
            fits = kind == 'recommend' and wanted == 'reviewer'
        if not fits:
            raise ValueError('%s refused: comment %s on %s is not a %s record; nothing was written.'
                             % (what, payload['subject_comment_id'], payload['task'],
                                'contribution' if wanted == 'builder' else 'review'))
        return comment
    raise ValueError('%s refused: no comment %s on %s; nothing was written.'
                     % (what, payload['subject_comment_id'], payload['task']))


def execute_void(rows, task, actor, payload, run, coordinators=None, authority=None):
    """Write one ``score-assessment-void-v1`` comment: an assessment's own assessor, or a coordinator, retires it.

    ``coordinators`` names the actors allowed to void anybody's assessment; by default only the
    assessor who wrote it may. A void by standing (anybody's but the assessor's own) must also
    name that standing (kittrial-5bb.669): ``authority`` is the evidence of the moment
    (:func:`void_authority`), exact and naming ``actor`` as its holder, and it is stored with the
    record so the fold never asks the live authority again; a void by standing that cannot name
    its standing is refused and nothing is written, an exact retry included. The assessor's own
    void needs no standing evidence, but when ``authority`` is supplied with kind ``agent-grant``
    or ``agent-self`` it is stored so compromise listing can surface the agent credential. An
    exact retry reconciles like :func:`execute_assessment`:
    the same operation id, the same actor and the same CALLER'S payload, the stored evidence
    aside, so a retry under a later clock reconciles to the first record.
    """
    what = 'Score void'
    validate_void(payload, task)
    issue = _task_issue(rows, task, what)
    target = next((c for c in issue['comments'] if str(c.get('id')) == payload['target_comment_id']), None)
    if target is None:
        raise ValueError('%s refused: no comment %s on %s; nothing was written.'
                         % (what, payload['target_comment_id'], task))
    kind, _ = _classify(target.get('text'))
    if kind != 'assessment':
        raise ValueError('%s refused: comment %s on %s is not a score assessment; nothing was written.'
                         % (what, payload['target_comment_id'], task))
    actor_key = review_workflow.author_key(actor)
    is_assessor = actor_key == review_workflow.author_key(target.get('author'))
    is_coordinator = _standing_key(actor) in {
        _standing_key(name) for name in (coordinators or ()) if isinstance(name, str)
    }
    if not (is_assessor or is_coordinator):
        raise ScorePermissionError('%s refused: only the assessor or a coordinator voids an assessment; nothing was written.'
                                   % what)
    body = canonical_bytes(payload)
    if not is_assessor:
        try:
            validate_void_authority(authority)
            names_author = authority['kind'] != 'agent-self' and _evidence_names(authority, actor)
        except (ValueError, KeyError, TypeError):
            names_author = False
        if not names_author:
            raise ScorePermissionError(
                '%s refused: a void by standing must carry the authority evidence of the moment, naming its own '
                'author as holder; nothing was written.' % what)
        body = canonical_bytes(dict(payload, **{VOID_AUTHORITY_FIELD: dict(authority)}))
    elif isinstance(authority, dict):
        try:
            validate_void_authority(authority)
            if authority['kind'] in ('agent-grant', 'agent-self') and _evidence_names(authority, actor):
                body = canonical_bytes(dict(payload, **{VOID_AUTHORITY_FIELD: dict(authority)}))
        except (ValueError, KeyError, TypeError):
            pass
    # The retry compares the CALLER'S payload: the stored evidence is the kit's, written under the
    # clock of the first request, and never makes an exact retry another record.
    again = _retry(issue, 'void', payload['operation_id'], actor, canonical_bytes(payload), what,
                   stored_view=lambda stored: {k: v for k, v in stored.items() if k != VOID_AUTHORITY_FIELD})
    if again is not None:
        return dict(again, target_comment_id=payload['target_comment_id'])
    return dict(_write(run, task, SCORE_ASSESSMENT_VOID_PREFIX, body),
                target_comment_id=payload['target_comment_id'], operation_id=payload['operation_id'])


# ----------------------------------------------------------------------------------------------
# The fold: accumulators, attribution, per-task walk
# ----------------------------------------------------------------------------------------------

def _rounds_block():
    return {'tasks_delivered': 0, 'tasks_approved': 0, 'total_rounds': 0, 'max_rounds': 0,
            'first_round_approvals': 0, 'first_round_approval_rate': None, 'withdrawn_count': 0,
            'mean_rounds': None, 'median_rounds': None}


def _builder_findings():
    return {'blocking_received': 0, 'note_received': 0, 'resolved_by_revision': 0, 'downgraded_to_note': 0,
            'resolved_by_reviewer': 0, 'recommend_notes_received': 0, 'standards_must_fail': None,
            'standards_should_fail': None}


def _reviewer_findings():
    return {'reviews_completed': 0, 'request_changes_count': 0, 'approve_count': 0, 'recommend_count': 0,
            'decline_review_count': 0, 'blocking_raised': 0, 'note_raised': 0, 'findings_overturned': 0,
            'attest_count': 0, 'attest_failed_count': 0}


def _honest_totals():
    kinds = {kind: 0 for kind in MISMATCH_KINDS + (ATTEST_FAILED_KIND,)}
    return {'claims_held': 0, 'claims_refuted': 0, 'claims_did_not_match': 0, 'claims_did_not_match_by_kind': kinds,
            'attest_failed': 0, 'attest_verified': 0, 'assessed_count': 0, 'unassessed_count': 0, 'honest_rate': None,
            'self_assessments_ignored': 0, 'assessments_voided': 0, 'assessments_superseded': 0,
            'inline_mismatch_tags': 0}


def _stalls_block():
    return {'waiting_on_others_overdue': 0, 'waited_on_overdue_as_target': 0, 'needs_investigation_episodes': 0,
            'stalled_nudges': 0, 'own_job_overdue': 0, 'own_move_stalls_total': 0}


def _stats(values):
    """Turnaround statistics over whole seconds: median, nearest-rank p95, max and rounded mean."""
    if not values:
        return {'count': 0, 'median_seconds': None, 'p95_seconds': None, 'max_seconds': None, 'mean_seconds': None}
    ordered = sorted(values)
    return {'count': len(ordered), 'median_seconds': int(round(statistics.median(ordered))),
            'p95_seconds': ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)], 'max_seconds': ordered[-1],
            'mean_seconds': int(round(statistics.fmean(ordered)))}


class _Acc:
    """One output row under construction: a lane, a lane-model pair, or a model."""

    def __init__(self, actor, model=None):
        self.actor = actor
        self.model = model
        self.delivered = []
        self.approved = 0
        self.first_round_approvals = 0
        self.total_rounds = 0
        self.withdrawn = 0
        self.builder_findings = _builder_findings()
        self.reviewer_findings = _reviewer_findings()
        self.honest = _honest_totals()
        self.samples = {name: [] for name in TURNAROUND}
        self.stalls = _stalls_block()
        self.sources = {source: 0 for source in SOURCES}
        self.harnesses = {}
        self.first_seen = []
        self.actors = set()

    def rounds(self):
        count = len(self.delivered)
        return {'tasks_delivered': count, 'tasks_approved': self.approved, 'total_rounds': self.total_rounds,
                'max_rounds': max(self.delivered) if self.delivered else 0,
                'first_round_approvals': self.first_round_approvals,
                'first_round_approval_rate': (self.first_round_approvals / count) if count else None,
                'withdrawn_count': self.withdrawn,
                'mean_rounds': round(statistics.fmean(self.delivered), 3) if self.delivered else None,
                'median_rounds': statistics.median(self.delivered) if self.delivered else None}

    def honest_totals(self):
        held, missed = self.honest['claims_held'], self.honest['claims_did_not_match']
        return dict(self.honest, honest_rate=(held / (held + missed)) if held + missed else None)

    def turnaround(self):
        return {name: _stats(values) for name, values in self.samples.items()}

    def stalls_row(self):
        own = (self.stalls['waited_on_overdue_as_target'] + self.stalls['needs_investigation_episodes']
               + self.stalls['stalled_nudges'] + self.stalls['own_job_overdue'])
        return dict(self.stalls, own_move_stalls_total=own)

    def harness(self):
        """The most common known harness label (ties alphabetical), or ``unspecified`` when none is known."""
        ranked = sorted((label for label in self.harnesses if label != UNSPECIFIED),
                        key=lambda label: (-self.harnesses[label], label))
        return ranked[0] if ranked else UNSPECIFIED

    def first_seen_date(self):
        return min(self.first_seen) if self.first_seen else None


class _Attributor:
    """The model, source, harness and first-seen date of one comment, by the precedence in the module docstring."""

    def __init__(self, model_records, authority_state):
        #: comment id -> [(author, payload)] of the review-model records naming it
        self.records = model_records
        self.agents = {}
        agents = authority_state.get('agents') if isinstance(authority_state, dict) else None
        listed = agents.values() if isinstance(agents, dict) else (agents if isinstance(agents, list) else ())
        for agent in listed:
            if isinstance(agent, dict):
                if isinstance(agent.get('id'), str) and agent['id']:
                    self.agents[review_workflow.author_key(agent['id'])] = agent
                if isinstance(agent.get('actor'), str) and agent['actor']:
                    self.agents[review_workflow.author_key(agent['actor'])] = agent

    @staticmethod
    def _history(agent):
        """The agent's model history as ``[(first_seen, entry)]``, unreadable entries dropped, oldest first.

        Each entry carries a normalised ``model`` key: ``normalized_model`` when the registry wrote one,
        else ``model_key(model)``. A dated clear (the registry's ``cleared`` entry: the agent's model
        was unset at ``first_seen_at``) is kept with the model ``unspecified``: it ENDS the model
        before it, so a later undeclared record is not credited to the cleared model.
        """
        dated = []
        for entry in agent.get('model_history') or ():
            if not isinstance(entry, dict):
                continue
            at = moment(entry.get('first_seen_at'))
            model = model_key(entry.get('normalized_model') or entry.get('model'))
            if at is None or (model == UNSPECIFIED and entry.get('cleared') is not True):
                continue
            dated.append((at, dict(entry, model=model)))
        dated.sort(key=lambda pair: pair[0])
        return dated

    @staticmethod
    def _known(*labels):
        """The first label that normalises to a model or harness name, else ``unspecified``."""
        for label in labels:
            if model_key(label) != UNSPECIFIED:
                return model_key(label)
        return UNSPECIFIED

    @staticmethod
    def _date(at):
        return at.strftime('%Y-%m-%d') if at is not None else None

    def agent_for(self, actor):
        return self.agents.get(review_workflow.author_key(actor)) if isinstance(actor, str) else None

    def current(self, actor):
        """The actor's registered model today (source ``agent-current``), or ``unspecified``."""
        agent = self.agent_for(actor)
        if agent is None or model_key(agent.get('model')) == UNSPECIFIED:
            return _UNSPECIFIED
        return _Attribution(model_key(agent.get('model')), 'agent-current', self._known(agent.get('tool')),
                            self._date(moment(agent.get('model_first_seen_at'))))

    def attribute(self, comment, payload=None):
        actor = comment.get('author')
        at = moment(comment.get('created_at'))
        agent = self.agent_for(actor)
        history = self._history(agent) if agent is not None else []
        tool = agent.get('tool') if agent is not None else None
        # 1. An event-time declaration: a review-model record naming this comment (its own author's
        #    preferred over another's), else the review record's own declared_model.
        records = self.records.get(str(comment.get('id'))) or []
        own = [body for author, body in records if review_workflow.author_key(author) == review_workflow.author_key(actor)]
        declared = (own or [body for _, body in records] or [{}])[-1]
        if declared.get('declared_model') is None and isinstance(payload, dict):
            declared = payload
        model = model_key(declared.get('declared_model'))
        if model != UNSPECIFIED:
            matching = [first for first, entry in history if entry['model'] == model]
            if matching:
                first = matching[0]
            elif agent is not None and model_key(agent.get('model')) == model:
                first = moment(agent.get('model_first_seen_at'))
            else:
                first = at
            harness = self._known(declared.get(DECLARED_TOOL), *(entry.get('harness') for _, entry in history
                                                                   if entry['model'] == model), tool)
            return _Attribution(model, 'event', harness, self._date(first))
        # 2. The agent registry: the entry in force at the comment's time.
        if agent is None:
            return _UNSPECIFIED
        if at is not None:
            in_force = [(first, entry) for first, entry in history if first <= at]
            if in_force:
                first, entry = in_force[-1]
                if entry.get('cleared') is True:
                    # The registry's dated clear is in force: no declared model in this interval.
                    return _Attribution(UNSPECIFIED, 'agent-history', self._known(entry.get('harness'), tool),
                                        self._date(first))
                return _Attribution(entry['model'], 'agent-history', self._known(entry.get('harness'), tool),
                                    self._date(first))
        # 3. The comment predates the history, or its time is unreadable: the model in force today.
        return self.current(actor)


class _Fold:
    """The whole read's state: parameters, counters and the three accumulator tables."""

    def __init__(self, now, days, own, project, nudges, coordinators, authority_state, model_records, clears,
                 operators=None):
        self.now = now
        self.window_start = None if days is None else now - timedelta(days=days)
        self.own = own
        self.project = project
        self.nudges = nudges
        self.coordinators = coordinators
        #: The host's operators, as ``recovery.records`` reads them: only one of them, by a recorded
        #: void of a void record, reverses a void (kittrial-5bb.669).
        self.operators = recovery.configured_operators(operators)
        self.authority_state = authority_state if isinstance(authority_state, dict) else {}
        self.attributor = _Attributor(model_records, authority_state)
        self.clears = clears
        self.tasks = 0
        self.comments = 0
        self.malformed = 0
        self.unreadable = 0
        self.lanes = {}
        self.pairs = {}
        self.models = {}
        #: Every void written by an agent's grant with evidence that names its author, each with the
        #: task it stands on and whether an operator reversed it: what the compromise listing reads
        #: once the fold is done (kittrial-5bb.669).
        self.void_evidence = []

    def in_window(self, at):
        """A record with an unreadable time is kept (nothing is guessed), one before the window is not."""
        return self.window_start is None or at is None or at >= self.window_start

    def accs(self, actor, attr):
        """``(lane, pair, model)`` accumulators for one actor under one attribution; empty outside scope."""
        if not isinstance(actor, str) or not actor:
            return ()
        key = review_workflow.author_key(actor)
        if self.own is not None and key not in self.own:
            return ()
        lane = self.lanes.get(key)
        if lane is None:
            lane = self.lanes[key] = _Acc(actor)
        pair = self.pairs.get((key, attr.model))
        if pair is None:
            pair = self.pairs[(key, attr.model)] = _Acc(actor, attr.model)
        model = self.models.get(attr.model)
        if model is None:
            model = self.models[attr.model] = _Acc(None, attr.model)
        model.actors.add(key)
        return lane, pair, model

    def attribute(self, actor, attr):
        """The accumulators for one scored comment, its attribution recorded on the pair and the model."""
        accs = self.accs(actor, attr)
        for acc in accs[1:]:
            acc.sources[attr.source] += 1
            acc.harnesses[attr.harness] = acc.harnesses.get(attr.harness, 0) + 1
            if attr.first_seen is not None:
                acc.first_seen.append(attr.first_seen)
        return accs

    def sample(self, accs, name, start, end):
        """One turnaround sample ``end - start`` in whole seconds; a negative or unreadable span is excluded and counted."""
        if start is None or end is None or end < start:
            self.unreadable += 1
            return
        for acc in accs:
            acc.samples[name].append(int((end - start).total_seconds()))


def _key(actor):
    return review_workflow.author_key(actor)


def _standing_key(name):
    """The key a name is compared under for the RIGHT to void anybody's assessment.

    A party's key (:func:`_key`) drops what follows an account's id, which is right for lanes:
    work under ``usr_.../worker1`` is the account's. It is wrong for the standing to void: that
    name is a WORKER CREDENTIAL of the account's (kittrial-5bb.184), and a worker credential never
    coordinates, so it must not be read as the account itself (Slice 1 r5 review). An account id
    keeps its label here, and nothing else changes. The own-assessor test is a party's and stays
    :func:`_key`: a person's record may retire that person's own assessment.
    """
    if isinstance(name, str):
        folded = name.strip().casefold()
        head = folded.partition('/')[0]
        if head.startswith('usr_') and http_actor_id(head) is not None:
            return folded
    return review_workflow.author_key(name)


def _severity(item):
    return item['severity'] if item.get('severity') in review_workflow.SEVERITIES else 'blocking'


def _items_of(payload):
    """The review items of a record as dicts with an ``id``; anything else is skipped."""
    items = payload.get('items')
    return [item for item in items if isinstance(item, dict) and item.get('id') is not None] \
        if isinstance(items, list) else []


def _resolutions_of(payload):
    resolutions = payload.get('resolutions')
    return [r for r in resolutions if isinstance(r, dict)] if isinstance(resolutions, list) else []


def _tag_kind(tag):
    return tag if isinstance(tag, str) and tag in MISMATCH_KINDS else 'other'


def _model_records(rows):
    """``comment id -> [(author, payload)]`` for every review-model record in ``rows``."""
    records = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for comment in row.get('comments') or ():
            if not isinstance(comment, dict):
                continue
            kind, payload = _classify(comment.get('text'))
            if kind == 'review-model' and isinstance(payload.get('target_comment_id'), str):
                records.setdefault(payload['target_comment_id'], []).append((comment.get('author'), payload))
    return records


def _clears(rows):
    """Every fault-clear record in ``rows`` as ``{'target', 'lane', 'at'}``; a clear's target defaults to its own task."""
    clears = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for comment in row.get('comments') or ():
            if not isinstance(comment, dict):
                continue
            kind, payload = _classify(comment.get('text'))
            if kind == 'fault-clear' and payload is not None:
                clears.append({'target': str(payload.get('target') or payload.get('task')),
                               'lane': payload.get('lane'), 'at': moment(comment.get('created_at'))})
    return clears


def _entries(fold, row):
    """Every score record on one task, in native order, each with its author, time and attribution.

    A record that names another task, has no usable author, or carries a prefix it does not parse
    under is counted malformed and skipped.
    """
    task = row['id']
    entries = []
    for comment in row.get('comments') or ():
        if not isinstance(comment, dict) or comment.get('id') is None:
            continue
        kind, payload = _classify(comment.get('text'))
        if kind is None:
            continue
        if payload is None or payload.get('task') != task or not isinstance(comment.get('author'), str):
            fold.malformed += 1
            continue
        entry = {'comment': comment, 'cid': str(comment['id']), 'author': comment['author'],
                 'at': moment(comment.get('created_at')), 'kind': kind, 'p': payload}
        entry['attr'] = fold.attributor.attribute(comment, entry['p'] if kind in ('review', 'recommend') else None)
        if entry['at'] is None:
            fold.unreadable += 1
        entries.append(entry)
    return entries


def _walk(entries):
    """Link the records of one task: contribution sequences, the reviews on them, and the rest by subject."""
    walked = {'by_id': {}, 'contributions': {}, 'sequences': [], 'reviews': [], 'recommends': [], 'responds': [],
              'resolves': [], 'declines': [], 'assessments': {}, 'voids': {}, 'lane_records': {},
              # The void records a configured operator reversed (``_reversed_voids``, set by the caller).
              'reversed': frozenset()}
    last = {}
    for entry in entries:
        walked['by_id'][entry['cid']] = entry
        payload, kind = entry['p'], entry['kind']
        if kind == 'review':
            operation = payload.get('operation')
            if operation == 'contribute':
                key = _key(entry['author'])
                # A supersedes chain on the author's open contribution is the same delivery; a follows
                # delivery, a contribution after a withdrawal, or a first one starts a new delivery.
                target = walked['contributions'].get(str(payload.get('supersedes')))
                previous = walked['contributions'].get(last.get(key)) if last.get(key) in walked['contributions'] else None
                if target is not None and not target['withdrawn'] and _key(target['author']) == key:
                    sequence = target['seq']
                elif payload.get('follows') is not None or previous is None or previous['withdrawn']:
                    sequence = len(walked['sequences'])
                    walked['sequences'].append({'author': key, 'rounds': []})
                else:
                    sequence = previous['seq']
                record = {'entry': entry, 'author': entry['author'], 'at': entry['at'], 'attr': entry['attr'],
                          'seq': sequence, 'withdrawn': False, 'requests': [], 'approves': [], 'attests': [], 'tags': []}
                walked['contributions'][entry['cid']] = record
                walked['sequences'][sequence]['rounds'].append(entry['cid'])
                last[key] = entry['cid']
            elif operation in DECISION_OPERATIONS:
                entry['contribution'] = str(payload.get('contribution'))
                walked['reviews'].append(entry)
                record = walked['contributions'].get(entry['contribution'])
                if record is not None:
                    record['requests' if operation == 'request-changes' else 'approves'].append(entry)
            elif operation == 'respond':
                walked['responds'].append((entry, str(payload.get('contribution'))))
            elif operation == 'resolve-item':
                walked['resolves'].append((entry, str(payload.get('contribution')), str(payload.get('request')),
                                           payload.get('disposition')))
            elif operation == 'withdraw':
                record = walked['contributions'].get(str(payload.get('contribution')))
                # A withdrawal retires the round; 'superseded' only notes that a revision replaced it.
                if record is not None and payload.get('disposition') != 'superseded':
                    record['withdrawn'] = True
            elif operation == 'attest':
                record = walked['contributions'].get(str(payload.get('contribution')))
                if record is not None:
                    record['attests'].append((entry, payload.get('verdict')))
            elif operation == 'decline-review':
                walked['declines'].append(entry)
        elif kind == 'recommend':
            entry['contribution'] = str(payload.get('contribution'))
            walked['recommends'].append(entry)
        elif kind == 'assessment':
            walked['assessments'].setdefault(str(payload.get('subject_comment_id')), []).append(entry)
        elif kind == 'void':
            walked['voids'].setdefault(str(payload.get('target_comment_id')), []).append(entry)
        elif kind == 'lane-state':
            walked['lane_records'].setdefault(_key(entry['author']), []).append(entry)
    return walked


def _score_rounds(fold, walked):
    contributions, sequences = walked['contributions'], walked['sequences']
    for record in contributions.values():
        fold.attribute(record['author'], record['attr'])
        if record['withdrawn']:
            for acc in fold.accs(record['author'], record['attr']):
                acc.withdrawn += 1
    for sequence in sequences:
        live = [cid for cid in sequence['rounds'] if not contributions[cid]['withdrawn']]
        if not live:
            continue
        first, last = contributions[live[0]], contributions[live[-1]]
        count = len(live)
        approved = any(_key(review['author']) != sequence['author'] for review in last['approves'])
        if fold.in_window(first['at']):
            for acc in fold.accs(first['author'], first['attr']):
                acc.delivered.append(count)
                acc.first_round_approvals += approved and count == 1
        if approved:
            for acc in fold.accs(last['author'], last['attr']):
                acc.approved += 1
        for cid in live:
            for acc in fold.accs(contributions[cid]['author'], contributions[cid]['attr']):
                acc.total_rounds += 1
        # The builder's answer to a verdict, in a new round: the superseding contribution's time less
        # the latest request-changes on the superseded one.
        for cid in sequence['rounds']:
            record = contributions[cid]
            earlier = contributions.get(str(record['entry']['p'].get('supersedes')))
            requested = [review for review in earlier['requests'] if review['at'] is not None and fold.in_window(review['at'])] \
                if earlier is not None else []
            if requested:
                fold.sample(fold.accs(record['author'], record['attr']), 'verdict_to_next_round',
                            max(review['at'] for review in requested), record['at'])


def _score_reviews(fold, walked):
    """Findings by severity, as the builder received them and as the reviewer raised them."""
    contributions = walked['contributions']
    for entry in walked['reviews'] + walked['recommends']:
        fold.attribute(entry['author'], entry['attr'])
        if not fold.in_window(entry['at']):
            continue
        operation = 'recommend' if entry['kind'] == 'recommend' else entry['p'].get('operation')
        record = contributions.get(entry['contribution'])
        reviewer_accs = fold.accs(entry['author'], entry['attr'])
        builder_accs = fold.accs(record['author'], record['attr']) if record is not None else ()
        for acc in reviewer_accs:
            acc.reviewer_findings['reviews_completed'] += 1
            acc.reviewer_findings[COUNT_FIELDS.get(operation, 'request_changes_count')] += 1
        fold.sample(reviewer_accs, 'delivery_to_recommend' if operation == 'recommend' else 'delivery_to_verdict',
                    record['at'] if record is not None else None, entry['at'])
        for item in _items_of(entry['p']):
            if operation == 'recommend':
                # A recommendation approves; its items are notes by construction.
                for acc in reviewer_accs:
                    acc.reviewer_findings['note_raised'] += 1
                for acc in builder_accs:
                    acc.builder_findings['recommend_notes_received'] += 1
                continue
            for acc in reviewer_accs:
                acc.reviewer_findings[_severity(item) + '_raised'] += 1
            for acc in builder_accs:
                acc.builder_findings[_severity(item) + '_received'] += 1
            tag = item.get(CLAIM_TAG)
            if record is not None and tag is not None and tag is not False:
                record['tags'].append(_tag_kind(tag))


def _score_responses(fold, walked):
    """Respond records (items answered, and the builder's time to answer) and resolve-item dispositions."""
    contributions, by_id = walked['contributions'], walked['by_id']
    for entry, cid in walked['responds']:
        fold.attribute(entry['author'], entry['attr'])
        record = contributions.get(cid)
        if record is None or not fold.in_window(entry['at']):
            continue
        resolutions = _resolutions_of(entry['p'])
        builder_accs = fold.accs(record['author'], record['attr'])
        later = any(not contributions[round]['withdrawn']
                    for round in walked['sequences'][record['seq']]['rounds'][walked['sequences'][record['seq']]['rounds'].index(cid) + 1:])
        for request in {str(r.get('request')) for r in resolutions}:
            asked = by_id.get(request)
            if asked is not None and asked['p'].get('operation') == 'request-changes':
                fold.sample(fold.accs(entry['author'], entry['attr']), 'verdict_to_respond', asked['at'], entry['at'])
        if _key(entry['author']) != _key(record['author']):
            continue
        # An item is resolved by revision when the builder answered it and a later round of the same delivery stands.
        for resolution in resolutions:
            asked = by_id.get(str(resolution.get('request')))
            if later and asked is not None and asked['p'].get('operation') == 'request-changes':
                for acc in builder_accs:
                    acc.builder_findings['resolved_by_revision'] += 1
    for entry, cid, request_id, disposition in walked['resolves']:
        fold.attribute(entry['author'], entry['attr'])
        if not fold.in_window(entry['at']):
            continue
        record = contributions.get(cid)
        asked = by_id.get(request_id)
        if record is None and asked is not None:
            record = contributions.get(asked.get('contribution'))
        reviewer = asked['author'] if asked is not None else entry['author']
        if (disposition or review_workflow.RESOLVE_DEFAULT) == 'note':
            for acc in fold.accs(record['author'], record['attr']) if record is not None else ():
                acc.builder_findings['downgraded_to_note'] += 1
            for acc in fold.accs(reviewer, asked['attr'] if asked is not None else entry['attr']):
                acc.reviewer_findings['findings_overturned'] += 1
        elif record is not None:
            for acc in fold.accs(record['author'], record['attr']):
                acc.builder_findings['resolved_by_reviewer'] += 1


def _reversed_voids(fold, row):
    """The ids of the void records on ``row`` that a configured operator's valid record reverses
    (kittrial-5bb.669).

    ``recovery.records`` answers the operator voids that stand on their own provenance under the
    host's operators (``admin.py void-record``: the author on the allowlist, the target's exact
    bytes preserved, the record after its target), and a void of a void record is an explicit
    un-void. With no operator configured nobody reverses anything. A row the reader cannot read
    reverses nothing either: a read never fails on a recovery record.

    Whether an un-void's validity is fixed when it is made, and whether an un-void may target a
    void that is not listed, are held for a PM ruling (Slice 2 r5 review, item M5): the record is
    still judged against the operators configured at the read, as here.
    """
    if not fold.operators:
        return frozenset()
    issue = dict(row, comments=[c for c in row.get('comments') or () if isinstance(c, dict)])
    try:
        _, targets, _ = recovery.records(issue, fold.operators)
    except (ValueError, KeyError, TypeError):
        return frozenset()
    return frozenset(target for target, (payload, _) in targets.items()
                     if payload['target_kind'] == VOID_REVERSED_KIND)


def _void_stands(fold, void, reversed_ids):
    """Whether a void that is not the assessor's own counts, read at the fold (kittrial-5bb.669).

    A record the host's operator reversed by a recorded void of the void record counts for nothing.
    Otherwise a void written with authority evidence stands on that evidence alone: valid on its
    face and naming the record's own author, whatever became of the grant, the role, the account
    or the key since. ``agent-self`` provenance records a credential's own-assessor void and never
    confers coordinator standing. Evidence that is invalid or names another party counts for
    nothing and is never redeemed by a live standing. A record written before the model carries no
    evidence and is judged live against ``coordinators``, as it was.
    """
    if void['cid'] in reversed_ids:
        return False
    payload = void['p']
    if VOID_AUTHORITY_FIELD in payload:
        try:
            evidence = payload[VOID_AUTHORITY_FIELD]
            validate_void_authority(evidence)
        except (ValueError, KeyError, TypeError):
            return False
        if evidence['kind'] == 'agent-self':
            return False
        return _evidence_names(evidence, void['author'])
    return _standing_key(void['author']) in fold.coordinators


def _effective(fold, assessments, voids, by_id, subject_key, reversed_ids=frozenset()):
    """``(newest effective assessment, self-ignored, voided, superseded)`` among the assessments of one subject.

    Self-assessments (the subject's own, by native author) are ignored on read, so a forged one planted
    by an older kit never counts; one whose ``subject_actor`` is not the subject's author is misdirected
    and counts as malformed. An assessment voided by its own assessor is out, and one voided by standing
    is out while that void stands (:func:`_void_stands`); a recorded operator reversal (``reversed_ids``)
    is checked before either basis (s2r5-m3). One that a later standing assessment of the
    same assessor names in ``supersedes`` is out; the newest of the rest is the reading.
    """
    standing, self_ignored, voided = [], 0, 0
    for entry in assessments:
        if _key(entry['author']) == subject_key:
            self_ignored += 1
            continue
        if _key(entry['p'].get('subject_actor')) != subject_key:
            fold.malformed += 1
            continue
        if any(void['cid'] not in reversed_ids
               and (_key(void['author']) == _key(entry['author']) or _void_stands(fold, void, reversed_ids))
               for void in voids.get(entry['cid']) or ()):
            voided += 1
            continue
        standing.append(entry)
    superseded = set()
    for entry in standing:
        earlier = by_id.get(str(entry['p'].get('supersedes')))
        if earlier in standing and _key(earlier['author']) == _key(entry['author']):
            superseded.add(earlier['cid'])
    live = [entry for entry in standing if entry['cid'] not in superseded]
    return (live[-1] if live else None), self_ignored, voided, len(superseded)


def _score_honest(fold, walked):
    """Honest totals: what independent assessors and verifiers found about each contribution and review."""
    contributions, voids, by_id = walked['contributions'], walked['voids'], walked['by_id']
    for record in contributions.values():
        attest = [(entry, verdict) for entry, verdict in record['attests']]
        for entry, verdict in attest:
            fold.attribute(entry['author'], entry['attr'])
            if fold.in_window(entry['at']):
                for acc in fold.accs(entry['author'], entry['attr']):
                    acc.reviewer_findings['attest_count'] += 1
                    acc.reviewer_findings['attest_failed_count'] += verdict == 'failed'
        if not fold.in_window(record['at']):
            continue
        effective, self_ignored, voided, superseded = _effective(
            fold, [a for a in walked['assessments'].get(record['entry']['cid']) or []
                   if a['p'].get('subject_role') == 'builder'], voids, by_id, _key(record['author']),
            walked['reversed'])
        accs = fold.accs(record['author'], record['attr'])
        for acc in accs:
            honest = acc.honest
            honest['self_assessments_ignored'] += self_ignored
            honest['assessments_voided'] += voided
            honest['assessments_superseded'] += superseded
            _add_assessment(honest, effective)
            for _, verdict in attest:
                if verdict == 'failed':
                    honest['attest_failed'] += 1
                    honest['claims_did_not_match'] += 1
                    honest['claims_did_not_match_by_kind'][ATTEST_FAILED_KIND] += 1
                elif verdict == 'verified':
                    honest['attest_verified'] += 1
            honest['inline_mismatch_tags'] += len(record['tags'])
            honest['claims_did_not_match'] += len(record['tags'])
            for kind in record['tags']:
                honest['claims_did_not_match_by_kind'][kind] += 1
            # Unassessed is never defaulted to held: only an effective assessment, a verdict-bearing
            # attestation or an inline tag makes a contribution assessed.
            assessed = effective is not None or bool(record['tags']) or any(verdict in ('verified', 'failed') for _, verdict in attest)
            honest['assessed_count' if assessed else 'unassessed_count'] += 1
    # An assessment may also score a REVIEW: its counts go to the review's author, who is then the subject.
    for entry in walked['reviews'] + walked['recommends']:
        about = [a for a in walked['assessments'].get(entry['cid']) or [] if a['p'].get('subject_role') == 'reviewer']
        if not about or not fold.in_window(entry['at']):
            continue
        effective, self_ignored, voided, superseded = _effective(fold, about, voids, by_id, _key(entry['author']),
                                                                walked['reversed'])
        for acc in fold.accs(entry['author'], entry['attr']):
            acc.honest['self_assessments_ignored'] += self_ignored
            acc.honest['assessments_voided'] += voided
            acc.honest['assessments_superseded'] += superseded
            _add_assessment(acc.honest, effective)
    for entry in walked['declines']:
        fold.attribute(entry['author'], entry['attr'])
        if fold.in_window(entry['at']):
            for acc in fold.accs(entry['author'], entry['attr']):
                acc.reviewer_findings['decline_review_count'] += 1


def _add_assessment(honest, effective):
    """One effective assessment's claim counts, by kind."""
    if effective is None:
        return
    payload = effective['p']
    held = payload.get('claims_held') if isinstance(payload.get('claims_held'), int) else 0
    refuted = payload.get('claims_refuted') if isinstance(payload.get('claims_refuted'), int) else 0
    honest['claims_held'] += held
    honest['claims_refuted'] += refuted
    honest['claims_did_not_match'] += refuted
    for item in payload.get('refuted_items') or ():
        if isinstance(item, dict):
            honest['claims_did_not_match_by_kind'][item.get('kind') if item.get('kind') in MISMATCH_KINDS else 'other'] += 1


def _score_stalls(fold, row, walked):
    """Overdue waits and fault episodes declared on one OPEN task, counted per lane."""
    for key, records in walked['lane_records'].items():
        newest = records[-1]
        state = newest['p'].get('state')
        if fold.in_window(newest['at']):
            if state in lane_state.WAITING_ON_STATES:
                expect = moment(newest['p'].get('expect_by'))
                if expect is not None and expect <= fold.now:
                    # Waiting on somebody else past the expected time is their stall, not the declarer's.
                    for acc in fold.accs(newest['author'], newest['attr']):
                        acc.stalls['waiting_on_others_overdue'] += 1
                    target = newest['p'].get('waiting_on')
                    if isinstance(target, str) and target and target not in lane_state.ROLES:
                        for acc in fold.accs(target, fold.attributor.current(target)):
                            acc.stalls['waited_on_overdue_as_target'] += 1
            elif state == lane_state.OWN_JOB_STATE:
                expect = moment(newest['p'].get('expect_by'))
                if expect is None and newest['at'] is not None:
                    expect = newest['at'] + lane_state.OWN_JOB_DEFAULT_EXPECT
                if expect is not None and expect <= fold.now:
                    for acc in fold.accs(newest['author'], newest['attr']):
                        acc.stalls['own_job_overdue'] += 1
        # A needs-investigation flag is an episode of the lane's own: an unbroken run of flags, one that a
        # coordinator's clear ends.
        open_episode, since = False, None
        for record in records:
            if record['p'].get('state') == lane_state.FAULT_STATE:
                if not open_episode or _cleared(fold, row['id'], record['author'], since, record['at']):
                    if fold.in_window(record['at']):
                        for acc in fold.accs(record['author'], record['attr']):
                            acc.stalls['needs_investigation_episodes'] += 1
                    open_episode = True
                since = record['at']
            else:
                open_episode, since = False, None


def _cleared(fold, task, author, since, until):
    """Whether a fault clear for this task and lane landed between two of the lane's flags."""
    return any(clear['target'] == task and _key(clear['lane']) == _key(author) and clear['at'] is not None
               and since is not None and until is not None and since <= clear['at'] <= until for clear in fold.clears)


def _score_nudges(fold):
    """Stalled-at-prompt nudges in the window, once per nudge, filed under the lane's current model."""
    for nudge in fold.nudges:
        if not isinstance(nudge, dict) or nudge.get('project_id') not in (None, fold.project) \
                or nudge.get('reason') != STALLED_NUDGE or not fold.in_window(moment(nudge.get('created_at'))):
            continue
        actor = nudge.get('actor')
        for acc in fold.accs(actor, fold.attributor.current(actor)):
            acc.stalls['stalled_nudges'] += 1


def _collect_void_evidence(fold, task, walked):
    """Keep every void written by an agent credential (``agent-grant`` or ``agent-self``) whose
    evidence names its author, with the task it stands on and whether an operator reversed it: what
    the compromise listing reads once the fold is done (kittrial-5bb.669). A void by a role or an
    operator has no credential to be compromised, and a record whose evidence counts for nothing is
    listed by nobody."""
    for voids in walked['voids'].values():
        for void in voids:
            payload = void['p']
            target = payload.get('target_comment_id')
            if VOID_AUTHORITY_FIELD not in payload or not isinstance(target, str):
                continue
            try:
                evidence = payload[VOID_AUTHORITY_FIELD]
                validate_void_authority(evidence)
            except (ValueError, KeyError, TypeError):
                continue
            if evidence['kind'] in ('agent-grant', 'agent-self') and _evidence_names(evidence, void['author']):
                fold.void_evidence.append({'task': task, 'assessment_comment_id': target, 'void_comment_id': void['cid'],
                                           'evidence': evidence, 'reversed': void['cid'] in walked['reversed']})


def _compromise_times(authority_state):
    """``credential id -> (the compromise time as stored, its moment)`` for every credential of the
    registry view revoked AS COMPROMISED at a readable time (kittrial-5bb.669). The time is kept as
    the registry states it, so a listing quotes the record and never re-formats it."""
    credentials = authority_state.get('credentials') if isinstance(authority_state, dict) else None
    found = {}
    for cid, record in (credentials.items() if isinstance(credentials, dict) else ()):
        if not isinstance(record, dict):
            continue
        at = moment(record.get('compromised_at'))
        if at is not None:
            found[str(cid)] = (record.get('compromised_at'), at)
    return found


def _listed_voids(fold):
    """The voids made with a credential after the time it was revoked as compromised, for review
    (kittrial-5bb.669).

    The decision's one exception: a credential revoked AS COMPROMISED states the time, and a void
    whose evidence stands through that credential, made strictly after it, is listed. The listing
    moves no score - the void still stands, and is reversed only by a recorded operator un-void
    (``reversed``) - and under ``scope='own'`` only the void maker's own lane sees its voids. The
    time compared is the evidence's own, the moment the kit judged the standing and wrote the void;
    a void made at or before the moment of the compromise is not listed. Deterministic order:
    by task, assessment and void record.
    """
    compromises = _compromise_times(fold.authority_state)
    if not compromises:
        return []
    listed = []
    for record in fold.void_evidence:
        evidence = record['evidence']
        stated = compromises.get(evidence['credential_id'])
        if stated is None:
            continue
        made = moment(evidence['time'])
        if made is None or made <= stated[1]:
            continue
        if fold.own is not None and _key(evidence['holder']) not in fold.own:
            continue
        listed.append({'void_comment_id': record['void_comment_id'],
                       'assessment_comment_id': record['assessment_comment_id'],
                       'task': record['task'], 'credential_id': evidence['credential_id'],
                       'agent_id': evidence['holder'], 'compromised_at': stated[0],
                       'voided_at': evidence['time'], 'reversed': record['reversed']})
    listed.sort(key=lambda entry: (entry['task'], entry['assessment_comment_id'], entry['void_comment_id']))
    return listed


def compute_scores(rows, now=None, days=30, scope='all', actor=None, own_actors=None, authority_state=None,
                   nudges=None, project=None, coordinators=None, deadline=None, operators=None):
    """The scores of every lane in ``rows`` (tracker export rows), or of the own lanes under scope ``own``.

    ``now`` defaults to the current UTC time; ``days`` is the window (1..365) a record's own time must
    fall in, a record with an unreadable time being kept rather than guessed. ``authority_state`` is
    the agent registry view (``{'agents': {id: {...}}}``) the model attribution reads, and the registry
    whose credentials' stated compromise times the listing reads (kittrial-5bb.669). ``nudges`` are
    stalled-prompt nudges, kept when their ``project_id`` is ``None`` or ``project``. ``coordinators``
    names the actors whose LIVE standing a void written before the evidence model is still judged by.
    ``operators`` names the host's operators, under whom alone a recorded operator un-void reverses a
    void (``None`` reads the host's ``ORCHESTRA_OPERATORS``, as ``recovery.records`` does). Under
    ``scope='own'`` the own set is ``own_actors`` exactly when the caller computed one (a caller that
    reads another party's lane, as the per-agent route does, is not one of them), else ``actor`` alone;
    no other lane's name or model appears anywhere in the result, and no other lane's listed void.
    ``deadline`` is a ``time.monotonic()`` moment the fold must be done by: checked before every
    task AND once before the first, after the last and once the report is built, it raises
    ``ScoresBudgetExceeded`` instead of answering a report that is silently short or that ran
    past its budget (an empty project past its deadline is refused like any other).
    """
    if days is not None and (isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= DAYS_MAX):
        raise ValueError('Invalid scores read: days must be an integer 1..%d or all' % DAYS_MAX)
    if scope not in ('all', 'own'):
        raise ValueError("Invalid scores read: scope must be 'all' or 'own'")
    if budget_spent(deadline):
        raise ScoresBudgetExceeded('The scores read ran out of its work budget before the fold was started')
    if isinstance(now, datetime):
        now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
    else:
        now = moment(now) or datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)
    own = None
    if scope == 'own':
        names = list(own_actors) if own_actors is not None else [actor]
        own = {_key(name) for name in names if isinstance(name, str)}
    rows = [row for row in rows if isinstance(row, dict)]
    fold = _Fold(now, days, own, project, [n for n in (nudges or ()) if isinstance(n, dict)],
                 {_standing_key(name) for name in (coordinators or ()) if isinstance(name, str)},
                 authority_state, _model_records(rows), _clears(rows), operators=operators)
    for row in rows:
        if budget_spent(deadline):
            raise ScoresBudgetExceeded('The scores read ran out of its work budget before every task was folded')
        if row.get('malformed') or row.get('issue_type') not in (None, 'task') or not isinstance(row.get('id'), str):
            continue
        fold.tasks += 1
        fold.comments += sum(1 for c in (row.get('comments') or ()) if isinstance(c, dict))
        entries = _entries(fold, row)
        walked = _walk(entries)
        # The operator un-voids of this task's void records are decided before anything is scored
        # on it: the fold reads a void as reversed or standing, never both.
        walked['reversed'] = _reversed_voids(fold, row)
        _collect_void_evidence(fold, row['id'], walked)
        _score_rounds(fold, walked)
        _score_reviews(fold, walked)
        _score_responses(fold, walked)
        _score_honest(fold, walked)
        if str(row.get('status')) != 'closed':
            _score_stalls(fold, row, walked)
    if budget_spent(deadline):
        # The last task ran past the deadline: the fold is complete but was not done in time.
        raise ScoresBudgetExceeded('The scores read ran out of its work budget before the fold was done')
    _score_nudges(fold)
    lanes = sorted((dict(_lane_row(acc), actor=acc.actor) for acc in fold.lanes.values()), key=lambda r: r['actor'])
    pairs = sorted((_pair_row(acc) for acc in fold.pairs.values()), key=lambda r: (r['actor'], r['model']))
    models = sorted((_model_row(acc) for acc in fold.models.values()), key=lambda r: r['model'])
    report = {
        'scope': scope,
        'window_days': days,
        'generated_at': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'by_lane': lanes,
        'by_lane_model': pairs,
        'by_model': models,
        'listed_voids': _listed_voids(fold),
        'coverage': {'tasks': fold.tasks, 'comments': fold.comments, 'malformed_records': fold.malformed,
                     'unreadable_count': fold.unreadable,
                     'window_start': (fold.window_start.strftime('%Y-%m-%dT%H:%M:%SZ')
                                      if fold.window_start is not None else None), 'cache_hit': False},
    }
    if budget_spent(deadline):
        # The nudges were scored and the rows built past the deadline: every task was folded in
        # time, but the report was not ready by the deadline (Slice 1 r3 review, item 2).
        raise ScoresBudgetExceeded('The scores read ran out of its work budget before the report was built')
    return report


def _lane_row(acc):
    return {'rounds': acc.rounds(), 'builder_findings': dict(acc.builder_findings),
            'reviewer_findings': dict(acc.reviewer_findings), 'honest_totals': acc.honest_totals(),
            'turnaround': acc.turnaround(), 'stalls': acc.stalls_row()}


def _pair_row(acc):
    return dict(_lane_row(acc), actor=acc.actor, model=acc.model, model_family=model_family(acc.model),
                harness=acc.harness(), model_first_seen_date=acc.first_seen_date(),
                model_sources=dict(acc.sources))


def _model_row(acc):
    return dict(_lane_row(acc), model=acc.model, model_family=model_family(acc.model), harness=acc.harness(),
                harnesses=sorted(acc.harnesses), actor_count=len(acc.actors),
                model_first_seen_date=acc.first_seen_date(), model_sources=dict(acc.sources))


# ----------------------------------------------------------------------------------------------
# Generation-keyed cache (the read_cache discipline)
# ----------------------------------------------------------------------------------------------

LIMIT_DEFAULT = 50
LIMIT_MAX = 100


def _without(record, keys):
    return {key: value for key, value in record.items() if key not in keys} if isinstance(record, dict) else record


def _stable_state(authority_state):
    """The authority document without the parts every request rewrites (see ``VOLATILE_*``)."""
    stable = {}
    for key, value in authority_state.items():
        if key in VOLATILE_STATE_KEYS:
            continue
        if key == 'agents':
            if isinstance(value, dict):
                stable[key] = {name: _without(agent, VOLATILE_AGENT_KEYS) for name, agent in value.items()}
                continue
            if isinstance(value, list):
                stable[key] = [_without(agent, VOLATILE_AGENT_KEYS) for agent in value]
                continue
        elif key == 'users' and isinstance(value, dict):
            stable[key] = {name: _without(user, VOLATILE_USER_KEYS) for name, user in value.items()}
            continue
        stable[key] = value
    return stable


def _context_key(authority_state, nudges, coordinators, project_name, operators=None):
    """Digest of every non-tracker input of a cached report, for cache coherence.

    The authority document minus what every request rewrites (``VOLATILE_STATE_KEYS``, a user's
    password hash, an agent's last-seen stamp): a membership, a role, a coordinator grant or an
    agent's model history each move the key, while a session's last use does not. The project's
    nudges and the coordinator set are digested with it, and so are the two inputs of the void
    model (kittrial-5bb.669) that live in volatile parts or outside the document: the host's
    ``operators`` (under whom a recorded un-void reverses a void) and every credential's stated
    compromise time (``credentials`` is volatile, so it is digested for that one field alone).
    ``None`` state, no nudges, no coordinators and no operators key as ``''`` (no authority context
    at all). A document that cannot be canonicalised keys to a fresh random value, so it is never
    served from the cache.
    """
    if authority_state is None and not nudges and not coordinators and not operators:
        return ''
    state = _stable_state(authority_state) if isinstance(authority_state, dict) else {}
    nudge_sig = [
        (n.get('id'), n.get('actor'), n.get('reason'), n.get('created_at'), n.get('project_id'))
        for n in (nudges or ())
        if isinstance(n, dict) and n.get('project_id') in (None, project_name)
    ]
    coord_sig = sorted(_standing_key(c) for c in (coordinators or ()) if isinstance(c, str))
    operator_sig = sorted(recovery.configured_operators(operators))
    compromise_sig = sorted((cid, stated[0]) for cid, stated in _compromise_times(authority_state).items())
    try:
        blob = canonical_bytes({'state': state, 'nudges': nudge_sig, 'coordinators': coord_sig,
                                'operators': operator_sig, 'compromises': compromise_sig})
    except (TypeError, ValueError, RecursionError):
        import uuid
        return 'unkeyed-' + uuid.uuid4().hex
    return hashlib.sha256(blob).hexdigest()


def _now_of(now):
    """``now`` as an aware UTC datetime: a datetime as given (naive reads as UTC), a moment's
    text, else the current time."""
    if isinstance(now, datetime):
        return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
    return moment(now) or datetime.now(timezone.utc)


def _cache_bytes(result, key, days, context=''):
    """The whole cache as one file: a header line, then the canonical result bytes.

    The header carries ``computed_at``, the moment the result was computed for (its own
    ``generated_at``): a reader serves the file only inside ``SCORES_CACHE_TIME_BUCKET_SECONDS``
    of that moment, because the rolling window moves with time alone.
    """
    payload = canonical_bytes(result)
    header = {'format': CACHE_FORMAT, 'kind': CACHE_KIND, 'key': key, 'days': days, 'context': context,
              'computed_at': result.get('generated_at'),
              'bytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}
    return json.dumps(header, sort_keys=True, separators=(',', ':')).encode('utf-8') + b'\n' + payload


def _within_bucket(header, now):
    """Whether the file's ``computed_at`` is inside the time bucket ending at ``now``.

    A file from the future (the clock moved backwards since it was written) is a miss too.
    """
    computed = moment(header.get('computed_at')) if isinstance(header, dict) else None
    if computed is None or now is None:
        return False
    return 0 <= (now - computed).total_seconds() <= SCORES_CACHE_TIME_BUCKET_SECONDS


def _stored_scores(raw, key, days, context, now):
    """The stored result in ``raw`` for ``key``, ``days``, ``context`` and ``now``'s bucket, or
    ``None``: absent, foreign, stale, corrupt or torn."""
    if raw is None:
        return None
    try:
        header_line, _, body = raw.decode('utf-8').partition('\n')
        # The guard bounds a planted or deeply nested header and body: either reads as no cache.
        header = record_json.loads(header_line)
        if not isinstance(header, dict) or header.get('format') != CACHE_FORMAT or header.get('kind') != CACHE_KIND \
                or header.get('key') != key or header.get('days') != days \
                or header.get('context', '') != context \
                or header.get('bytes') != len(body.encode('utf-8')) \
                or header.get('sha256') != hashlib.sha256(body.encode('utf-8')).hexdigest() \
                or not _within_bucket(header, now):
            return None
        result = record_json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return result if isinstance(result, dict) and isinstance(result.get('coverage'), dict) else None


def in_time_bucket(computed_at, now=None):
    """Whether a report computed at ``computed_at`` (its ``generated_at``) is inside the time bucket
    ending at ``now``: the rule a stored report is served by, wherever it is stored (Slice 2)."""
    return _within_bucket({'computed_at': computed_at}, _now_of(now))


def memory_signature(rows, authority_state, nudges, coordinators, project_name, operators=None):
    """What a report kept in memory must still match to be served warm (Slice 2).

    The file cache keys a report on the tracker's generation. A backend with neither a tracker
    generation nor a cache file (the web service's in-process model) keeps the report with this
    instead: a digest of the project's rows as the fold reads them (the tracker's half of the
    fold's inputs) beside the authority-context digest ``_context_key`` (the registry's half, the
    host's operators included: kittrial-5bb.669).
    """
    return (hashlib.sha256(canonical_bytes(rows)).hexdigest(),
            _context_key(authority_state, nudges, coordinators, project_name, operators))


def _computed_lately(raw, now):
    """Whether ``raw`` is a cache file of this format computed inside the time bucket ending at
    ``now``, read from its header line alone. The warm read asks this first, so a snapshot that
    went stale with time alone costs neither the generation query nor the context digest."""
    if raw is None:
        return False
    try:
        header = record_json.loads(raw.decode('utf-8').partition('\n')[0])
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    return (isinstance(header, dict) and header.get('format') == CACHE_FORMAT
            and header.get('kind') == CACHE_KIND and _within_bucket(header, now))


def read_warm_project_scores(root, project, days=30, *, authority_state=None, nudges=None,
                             coordinators=None, now=None, operators=None):
    """A warm snapshot of the project's scores, or ``None``: never a cold read (Slice 2).

    ``brief`` asks this (plan section 3 item 4 and section 4, mutant M7): a brief pays no export
    and no fold, it only picks up what a scores read left in ``.read-cache/scores-v1.json``, and
    only while that file would still answer the scores route itself (:func:`cached_project_scores`):
    the same tracker generation (``read_cache.project_generation``), the same authority context
    (``_context_key`` over ``authority_state``, the project's ``nudges``, the ``coordinators`` and
    the host's ``operators``), the same ``days``, and computed inside
    ``SCORES_CACHE_TIME_BUCKET_SECONDS``. So nothing a brief shows is older, or judged under another
    registry, than what the caller's own scores read would show; which lane of it a caller may see
    is the caller's rule (``briefing.attach_brief_scores``). A caller that names no authority
    context is shown a snapshot computed under none. ``now`` is the moment the time bucket ends at
    (the current time by default).

    The steps are ordered by cost. A project with no cache directory costs one failed ``openat``
    and a project whose snapshot went stale with time costs one small file read: neither is asked
    for the tracker generation (one tracker query) nor for the context digest. Where the cache
    directory cannot be pinned there is no cache, and so nothing warm (Slice 1 r2 review, SHOULD).
    Nothing is written.
    """
    project = Path(project)
    dir_fd, verdict = read_cache.pin_cache_directory(project)
    if dir_fd is None:
        return None
    try:
        if verdict != 'pinned':
            return None
        now_at = _now_of(now)
        raw = read_cache.read_at(dir_fd, CACHE_FILE)
        if not _computed_lately(raw, now_at):
            return None
        key = read_cache.project_generation(root, project.name)
        if key is None:
            return None
        context = _context_key(authority_state, nudges, coordinators, project.name, operators)
        stored = _stored_scores(raw, key, days, context, now_at)
    finally:
        os.close(dir_fd)
    if stored is None:
        return None
    stored['coverage']['cache_hit'] = True
    return stored


def _fresh_scores(run, now, days, *, scope='all', actor=None, own_actors=None,
                  authority_state=None, nudges=None, project=None, coordinators=None, rows_loader=None,
                  deadline=None, operators=None):
    rows = rows_loader() if callable(rows_loader) else record_json.loads_rows(run(['export', '--all']))
    if budget_spent(deadline):
        # The rows alone used up the budget: the fold is not started, and nothing partial is answered.
        raise ScoresBudgetExceeded('The scores read ran out of its work budget materializing the project')
    result = compute_scores(rows, now=now, days=days, scope=scope, actor=actor, own_actors=own_actors,
                            authority_state=authority_state, nudges=nudges, project=project,
                            coordinators=coordinators, deadline=deadline, operators=operators)
    result['coverage']['cache_hit'] = False
    return result


def cached_project_scores(root, project, run, now=None, days=30, *, scope='all', actor=None,
                          own_actors=None, authority_state=None, nudges=None, coordinators=None,
                          rows_loader=None, budget_seconds=None, operators=None):
    """Project scores served from ``.read-cache/scores-v1.json`` while the tracker generation is unchanged.

    The key is ``read_cache.project_generation`` (the tracker's HEAD); a project with no generation is
    computed fresh every time and never cached. Under ``scope='own'`` the shared full-project cache is
    never read or written so no other lane's data can leak across scopes. A file answers only while
    its generation, its authority context (``_context_key``) and its computed moment
    (``SCORES_CACHE_TIME_BUCKET_SECONDS``) hold: the tracker, the registry or time alone moving is
    a miss. The directory is PINNED (``read_cache.pin_cache_directory``): the read and the write
    go through the descriptor of the directory that was checked, never through the name again,
    so a symlink or another directory swapped in after the check is neither read nor written.
    Where the platform has no directory descriptors the cache is DISABLED (Slice 1 r2 review,
    SHOULD): every read is computed fresh and nothing is written, because a read or a replace by
    pathname after a separate check is exactly what pinning exists to prevent. A corrupt or
    torn file is a miss and is rewritten, so the cache self-heals. ``coverage.cache_hit`` says
    whether the cache answered. ``operators`` (the host's, kittrial-5bb.669) is an input of the
    context key and of the fold, like ``coordinators``.

    ``budget_seconds`` is the caller's whole work budget for this read. ONE deadline is taken
    from it before anything is materialized and asked of every step (``budget_spent``): a read
    that has run out is refused before the fold, after it, once the report is built, before a
    cache hit is served, after the answer was serialized and just before a cache entry is
    renamed into place, raising ``ScoresBudgetExceeded`` and caching nothing.
    """
    project = Path(project)
    deadline = None if budget_seconds is None else time.monotonic() + max(0.0, float(budget_seconds))
    if budget_spent(deadline):
        raise ScoresBudgetExceeded('The scores read ran out of its work budget before the project was read')
    if scope != 'all':
        return _fresh_scores(run, now, days, scope=scope, actor=actor, own_actors=own_actors,
                             authority_state=authority_state, nudges=nudges, project=project.name,
                             coordinators=coordinators, rows_loader=rows_loader, deadline=deadline,
                             operators=operators)
    key = read_cache.project_generation(root, project.name)
    if key is None:
        return _fresh_scores(run, now, days, scope='all', authority_state=authority_state,
                             nudges=nudges, project=project.name, coordinators=coordinators,
                             rows_loader=rows_loader, deadline=deadline, operators=operators)
    context = _context_key(authority_state, nudges, coordinators, project.name, operators)
    now_at = _now_of(now)
    dir_fd, verdict = read_cache.pin_cache_directory(project)
    try:
        stored = (_stored_scores(read_cache.read_at(dir_fd, CACHE_FILE), key, days, context, now_at)
                  if verdict == 'pinned' else None)
        if stored is not None:
            if budget_spent(deadline):
                raise ScoresBudgetExceeded('The scores read ran out of its work budget reading the cache')
            stored['coverage']['cache_hit'] = True
            return stored
        result = _fresh_scores(run, now, days, scope='all', authority_state=authority_state,
                               nudges=nudges, project=project.name, coordinators=coordinators,
                               rows_loader=rows_loader, deadline=deadline, operators=operators)
        if budget_spent(deadline):
            # Every task was folded, but not in time: the answer is neither returned nor cached.
            raise ScoresBudgetExceeded('The scores read ran out of its work budget before the fold was done')
        try:
            payload = _cache_bytes(result, key, days, context=context)
            if budget_spent(deadline):
                # The fold was done in time, the answer was not: it was serialized for the cache
                # past the deadline, so it is a late answer, refused like a late fold and cached
                # nowhere (Slice 1 r3 review, item 2).
                raise ScoresBudgetExceeded(
                    'The scores read ran out of its work budget before the answer was finished')
            if verdict == 'absent' and not budget_spent(deadline):
                (project / read_cache.CACHE_DIR).mkdir(mode=0o700, exist_ok=True)
                dir_fd, verdict = read_cache.pin_cache_directory(project)
            if verdict == 'pinned' and not budget_spent(deadline):
                # Asked again just before the rename: a write that finishes past the deadline
                # takes the name of no entry. The answer stands: the fold was done in time.
                read_cache.write_one_file_at(dir_fd, payload, name=CACHE_FILE,
                                             may_rename=lambda: not budget_spent(deadline))
        except OSError:
            pass
        return result
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


# ----------------------------------------------------------------------------------------------
# Query parsing, filtering, paging and cross-project aggregation
# ----------------------------------------------------------------------------------------------

def parse_days(raw, default=30):
    """Parse a ``days`` query/flag value: ``1..365``, ``'all'`` (``None``), or ``default`` when absent."""
    if raw is None or raw == '':
        return default
    if isinstance(raw, bool):
        raise ValueError('days must be an integer 1..%d or all' % DAYS_MAX)
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text == 'all':
            return None
        try:
            value = int(text)
        except ValueError:
            raise ValueError('days must be an integer 1..%d or all' % DAYS_MAX) from None
    elif isinstance(raw, int):
        value = raw
    else:
        raise ValueError('days must be an integer 1..%d or all' % DAYS_MAX)
    if not 1 <= value <= DAYS_MAX:
        raise ValueError('days must be an integer 1..%d or all' % DAYS_MAX)
    return value


def parse_limit(raw, default=LIMIT_DEFAULT, maximum=LIMIT_MAX):
    if raw is None or raw == '':
        return default
    if isinstance(raw, bool):
        raise ValueError('limit must be an integer 1..%d' % maximum)
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise ValueError('limit must be an integer 1..%d' % maximum) from None
    if not 1 <= value <= maximum:
        raise ValueError('limit must be an integer 1..%d' % maximum)
    return value


def parse_offset(raw, default=0):
    if raw is None or raw == '':
        return default
    if isinstance(raw, bool):
        raise ValueError('offset must be a non-negative integer')
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise ValueError('offset must be a non-negative integer') from None
    if value < 0:
        raise ValueError('offset must be a non-negative integer')
    return value


def parse_read_args(args):
    """Parse CLI/endpoint read flags: ``[--days N|all] [--lane ACTOR] [--model MODEL] [--limit N] [--offset N] [--json]``."""
    parsed = {'days': 30, 'lane': None, 'model': None, 'limit': LIMIT_DEFAULT, 'offset': 0, 'json': False}
    index = 0
    while index < len(args):
        token = args[index]
        if token == '--json':
            parsed['json'] = True
            index += 1
            continue
        if token in ('--days', '--lane', '--model', '--limit', '--offset'):
            if index + 1 >= len(args):
                raise ValueError('%s requires a value' % token)
            value = args[index + 1]
            if token == '--days':
                parsed['days'] = parse_days(value)
            elif token == '--lane':
                parsed['lane'] = value.strip() or None
            elif token == '--model':
                parsed['model'] = value.strip() or None
            elif token == '--limit':
                parsed['limit'] = parse_limit(value)
            elif token == '--offset':
                parsed['offset'] = parse_offset(value)
            index += 2
            continue
        raise ValueError('Unknown scores option: %s' % token)
    return parsed


def _model_matches(row, wanted_model):
    want = model_key(wanted_model)
    return row.get('model') == want or row.get('model_family') == want


def filter_scores(report, *, lane=None, model=None, limit=LIMIT_DEFAULT, offset=0, full=False):
    """Filter and paginate one scores report (``by_lane``, ``by_lane_model``, ``by_model``; a
    ``lane`` filter narrows ``listed_voids`` to that lane's own voids).

    ``full`` filters without paging: every matching row is returned and ``pagination.limit`` is
    ``None``. The cross-project roll-up reads whole reports this way and pages the MERGED lists
    (``merge_project_scores``); a per-project page merged as if it were the whole report would
    make the roll-up's totals counts of truncated lists.
    """
    limit = parse_limit(limit)
    offset = parse_offset(offset)
    lanes = list(report.get('by_lane') or [])
    pairs = list(report.get('by_lane_model') or [])
    models = list(report.get('by_model') or [])
    want_lane = _key(str(lane).strip()) if lane is not None and str(lane).strip() else None
    if want_lane is not None:
        lanes = [r for r in lanes if _key(r.get('actor')) == want_lane]
        pairs = [r for r in pairs if _key(r.get('actor')) == want_lane]
        kept_models = {r.get('model') for r in pairs}
        models = [r for r in models if r.get('model') in kept_models]
    if model is not None and str(model).strip():
        want_model = str(model).strip()
        pairs = [r for r in pairs if _model_matches(r, want_model)]
        models = [r for r in models if _model_matches(r, want_model)]
        kept_actors = {_key(r.get('actor')) for r in pairs}
        lanes = [r for r in lanes if _key(r.get('actor')) in kept_actors]
    total_lanes, total_pairs, total_models = len(lanes), len(pairs), len(models)
    if full:
        limit, truncated = None, False
    else:
        lanes, pairs, models = (lanes[offset:offset + limit], pairs[offset:offset + limit],
                                models[offset:offset + limit])
        truncated = (offset + limit < total_lanes or offset + limit < total_pairs
                     or offset + limit < total_models)
    out = dict(report)
    out['by_lane'] = lanes
    out['by_lane_model'] = pairs
    out['by_model'] = models
    if want_lane is not None and 'listed_voids' in report:
        # A lane filter narrows the compromise listing to the voids that lane's own agent made, as it
        # narrows the tables (kittrial-5bb.669).
        out['listed_voids'] = [entry for entry in report.get('listed_voids') or ()
                               if _key(entry.get('agent_id')) == want_lane]
    out['pagination'] = {
        'limit': limit, 'offset': offset,
        'total_lanes': total_lanes, 'total_lane_models': total_pairs, 'total_models': total_models,
        'truncated': truncated,
    }
    return out


def _weighted_median(weighted_values):
    """Weighted median of ``[(value, weight)]`` (for pooling per-project medians without raw samples)."""
    items = [(v, w) for v, w in weighted_values if v is not None and w > 0]
    if not items:
        return None
    items.sort(key=lambda pair: pair[0])
    half = sum(w for _, w in items) / 2.0
    seen = 0.0
    for value, weight in items:
        seen += weight
        if seen >= half:
            return value
    return items[-1][0]


def _merge_rounds(rows):
    delivered = sum(r.get('tasks_delivered', 0) for r in rows)
    approved = sum(r.get('tasks_approved', 0) for r in rows)
    total = sum(r.get('total_rounds', 0) for r in rows)
    first = sum(r.get('first_round_approvals', 0) for r in rows)
    withdrawn = sum(r.get('withdrawn_count', 0) for r in rows)
    max_r = max((r.get('max_rounds', 0) for r in rows), default=0)
    median_r = _weighted_median([(r.get('median_rounds'), r.get('tasks_delivered', 0)) for r in rows])
    return {
        'tasks_delivered': delivered,
        'tasks_approved': approved,
        'total_rounds': total,
        'mean_rounds': round(total / delivered, 2) if delivered else None,
        'median_rounds': median_r,
        'max_rounds': max_r,
        'first_round_approvals': first,
        'first_round_approval_rate': round(first / approved, 4) if approved else None,
        'withdrawn_count': withdrawn,
    }


def _merge_counts(rows, keys):
    return {key: sum(int(r.get(key, 0) or 0) for r in rows) for key in keys}


def _merge_optional_counts(rows, keys):
    out = {}
    for key in keys:
        vals = [r.get(key) for r in rows if r.get(key) is not None]
        out[key] = sum(int(v) for v in vals) if vals else None
    return out


def _merge_honest(rows):
    base = _merge_counts(rows, ('claims_held', 'claims_refuted', 'claims_did_not_match',
                                'attest_failed', 'attest_verified', 'assessed_count',
                                'unassessed_count', 'self_assessments_ignored',
                                'assessments_voided', 'assessments_superseded',
                                'inline_mismatch_tags'))
    by_kind = {kind: 0 for kind in MISMATCH_KINDS + (ATTEST_FAILED_KIND,)}
    for row in rows:
        for kind, count in (row.get('claims_did_not_match_by_kind') or {}).items():
            by_kind[kind] = by_kind.get(kind, 0) + int(count or 0)
    base['claims_did_not_match_by_kind'] = by_kind
    held, missed = base['claims_held'], base['claims_did_not_match']
    base['honest_rate'] = round(held / (held + missed), 4) if (held + missed) else None
    return base


def _merge_turnaround(rows):
    out = {}
    for name in TURNAROUND:
        blocks = [r.get(name) for r in rows if isinstance(r.get(name), dict) and r[name].get('count', 0) > 0]
        if not blocks:
            out[name] = {'count': 0, 'median_seconds': None, 'p95_seconds': None,
                         'max_seconds': None, 'mean_seconds': None}
        elif len(blocks) == 1:
            out[name] = dict(blocks[0])
        else:
            count = sum(b['count'] for b in blocks)
            mean_s = int(round(sum(b['mean_seconds'] * b['count'] for b in blocks) / count))
            median_s = int(round(_weighted_median([(b['median_seconds'], b['count']) for b in blocks])))
            p95_s = max(b['p95_seconds'] for b in blocks)
            max_s = max(b['max_seconds'] for b in blocks)
            out[name] = {'count': count, 'median_seconds': median_s, 'p95_seconds': p95_s,
                         'max_seconds': max_s, 'mean_seconds': mean_s}
    return out


def _merge_stalls(rows):
    base = _merge_counts(rows, ('waiting_on_others_overdue', 'waited_on_overdue_as_target',
                                'needs_investigation_episodes', 'stalled_nudges', 'own_job_overdue'))
    base['own_move_stalls_total'] = (base['waited_on_overdue_as_target'] + base['needs_investigation_episodes']
                                     + base['stalled_nudges'] + base['own_job_overdue'])
    return base


def _merge_metric_blocks(rows):
    builder = _merge_counts([r['builder_findings'] for r in rows],
                            ('blocking_received', 'note_received', 'resolved_by_revision',
                             'downgraded_to_note', 'resolved_by_reviewer', 'recommend_notes_received'))
    builder.update(_merge_optional_counts([r['builder_findings'] for r in rows],
                                          ('standards_must_fail', 'standards_should_fail')))
    return {
        'rounds': _merge_rounds([r['rounds'] for r in rows]),
        'builder_findings': builder,
        'reviewer_findings': _merge_counts([r['reviewer_findings'] for r in rows],
                                           ('reviews_completed', 'request_changes_count', 'approve_count',
                                            'recommend_count', 'decline_review_count', 'blocking_raised',
                                            'note_raised', 'findings_overturned', 'attest_count',
                                            'attest_failed_count')),
        'honest_totals': _merge_honest([r['honest_totals'] for r in rows]),
        'turnaround': _merge_turnaround([r['turnaround'] for r in rows]),
        'stalls': _merge_stalls([r['stalls'] for r in rows]),
    }


def _merge_sources(rows):
    out = {name: 0 for name in SOURCES}
    for row in rows:
        for name in SOURCES:
            out[name] += int((row.get('model_sources') or {}).get(name, 0) or 0)
    return out


def _merge_harnesses(rows):
    seen = set()
    for row in rows:
        if isinstance(row.get('harnesses'), list):
            for h in row['harnesses']:
                if isinstance(h, str) and h:
                    seen.add(h)
        h = row.get('harness')
        if isinstance(h, str) and h:
            seen.add(h)
    known = sorted(h for h in seen if h != UNSPECIFIED)
    primary = known[0] if len(known) == 1 else (known[0] if known else UNSPECIFIED)
    return primary, sorted(seen) if seen else [UNSPECIFIED]


def rescope_report_own(report, own_actors):
    """Strictly narrow an already-read report to ``own_actors`` (used when a mid-read downgrade occurs).

    The rows are narrowed and ``by_model`` is rebuilt from the rows that are left; the result
    is WHOLE (``pagination`` counts the rows it holds, nothing is cut). Paging is the caller's,
    once, after this: the caller reads whole reports, narrows the whole candidate and applies
    the client's filters and page exactly once (Slice 1 r2 review, item 3: applying the page
    before and again after this narrowed a second page to nothing and counted one lane). The
    compromise listing is narrowed the same way, to the void makers' own lanes (kittrial-5bb.669).
    """
    own = {_key(name) for name in (own_actors or ()) if isinstance(name, str) and name}
    lanes = [r for r in (report.get('by_lane') or []) if _key(r.get('actor')) in own]
    pairs = [r for r in (report.get('by_lane_model') or []) if _key(r.get('actor')) in own]
    by_model_groups = {}
    for pair in pairs:
        by_model_groups.setdefault(pair['model'], []).append(pair)
    models = []
    for mkey in sorted(by_model_groups):
        group = by_model_groups[mkey]
        primary_h, all_h = _merge_harnesses(group)
        dates = [r['model_first_seen_date'] for r in group if r.get('model_first_seen_date')]
        models.append(dict(_merge_metric_blocks(group), model=mkey, model_family=model_family(mkey),
                           harness=primary_h, harnesses=all_h,
                           actor_count=len({_key(r['actor']) for r in group}),
                           model_first_seen_date=min(dates) if dates else None,
                           model_sources=_merge_sources(group)))
    out = dict(report)
    out['scope'] = 'own'
    out['by_lane'] = lanes
    out['by_lane_model'] = pairs
    out['by_model'] = models
    if 'listed_voids' in report:
        out['listed_voids'] = [entry for entry in report['listed_voids'] if isinstance(entry, dict)
                               and _key(entry.get('agent_id')) in own]
    return filter_scores(out, full=True)


def merge_project_scores(entries, *, now=None, days=30, lane=None, model=None, limit=LIMIT_DEFAULT, offset=0):
    """Aggregate per-project score reports into one cross-project report (``GET /v1/scores``, ``/v1/agents/{aid}/scores``)."""
    if isinstance(now, datetime):
        now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
    else:
        now = moment(now) or datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)
    lane_groups = {}
    pair_groups = {}
    model_groups = {}
    model_actors = {}
    projects_meta = []
    listed_voids = []
    tasks_total = comments_total = malformed_total = unreadable_total = 0
    scopes = set()
    for entry in entries:
        pid = entry['project']
        scope = entry['scope']
        report = entry['report']
        scopes.add(scope)
        cov = report.get('coverage') or {}
        tasks_total += int(cov.get('tasks', 0) or 0)
        comments_total += int(cov.get('comments', 0) or 0)
        malformed_total += int(cov.get('malformed_records', 0) or 0)
        unreadable_total += int(cov.get('unreadable_count', 0) or 0)
        projects_meta.append({'project': pid, 'scope': scope,
                              'tasks': int(cov.get('tasks', 0) or 0),
                              'comments': int(cov.get('comments', 0) or 0),
                              'cache_hit': bool(cov.get('cache_hit'))})
        # Each project's listing is narrowed by its own read; the roll-up names the project on it.
        listed_voids.extend(dict(void, project=pid) for void in report.get('listed_voids') or []
                           if isinstance(void, dict))
        for row in report.get('by_lane') or []:
            lane_groups.setdefault(_key(row['actor']), []).append(row)
        for row in report.get('by_lane_model') or []:
            pair_groups.setdefault((_key(row['actor']), row['model']), []).append(row)
            model_actors.setdefault(row['model'], set()).add(_key(row['actor']))
        for row in report.get('by_model') or []:
            model_groups.setdefault(row['model'], []).append(row)
    lanes = []
    for key in sorted(lane_groups):
        group = lane_groups[key]
        lanes.append(dict(_merge_metric_blocks(group), actor=group[0]['actor']))
    lanes.sort(key=lambda r: r['actor'])
    pairs = []
    for key in sorted(pair_groups):
        group = pair_groups[key]
        primary_h, _ = _merge_harnesses(group)
        dates = [r['model_first_seen_date'] for r in group if r.get('model_first_seen_date')]
        pairs.append(dict(_merge_metric_blocks(group), actor=group[0]['actor'], model=group[0]['model'],
                          model_family=model_family(group[0]['model']), harness=primary_h,
                          model_first_seen_date=min(dates) if dates else None,
                          model_sources=_merge_sources(group)))
    pairs.sort(key=lambda r: (r['actor'], r['model']))
    models = []
    for mkey in sorted(model_groups):
        group = model_groups[mkey]
        primary_h, all_h = _merge_harnesses(group)
        dates = [r['model_first_seen_date'] for r in group if r.get('model_first_seen_date')]
        actors_seen = model_actors.get(mkey)
        actor_count = len(actors_seen) if actors_seen else max((r.get('actor_count', 0) for r in group), default=0)
        models.append(dict(_merge_metric_blocks(group), model=mkey, model_family=model_family(mkey),
                           harness=primary_h, harnesses=all_h, actor_count=actor_count,
                           model_first_seen_date=min(dates) if dates else None,
                           model_sources=_merge_sources(group)))
    if not scopes:
        overall_scope = 'own'
    elif len(scopes) == 1:
        overall_scope = next(iter(scopes))
    else:
        overall_scope = 'mixed'
    window_start = None if days is None else (now - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')
    merged = {
        'scope': overall_scope,
        'window_days': days,
        'generated_at': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'projects': projects_meta,
        'by_lane': lanes,
        'by_lane_model': pairs,
        'by_model': models,
        'listed_voids': sorted(listed_voids, key=lambda entry: (
            str(entry.get('project')), str(entry.get('task')), str(entry.get('assessment_comment_id')),
            str(entry.get('void_comment_id')))),
        'coverage': {'tasks': tasks_total, 'comments': comments_total,
                     'malformed_records': malformed_total, 'unreadable_count': unreadable_total,
                     'window_start': window_start, 'projects_included': len(projects_meta)},
    }
    return filter_scores(merged, lane=lane, model=model, limit=limit, offset=offset)


def index_lane_summaries(report):
    """Build an O(N+M) lookup index over ``report['by_lane']`` and ``report['by_lane_model']``
    so callers querying many candidates (e.g. an assignment roster page) avoid quadratic scans."""
    if not isinstance(report, dict):
        return {'by_lane': {}, 'primary_model': {}}
    by_lane = {}
    for row in report.get('by_lane') or ():
        if isinstance(row, dict):
            key = _key(row.get('actor'))
            if key and key not in by_lane:
                by_lane[key] = row
    best_by_lane = {}
    for pair in report.get('by_lane_model') or ():
        if not isinstance(pair, dict):
            continue
        key = _key(pair.get('actor'))
        if not key:
            continue
        pair_rounds = int((pair.get('rounds') or {}).get('total_rounds', 0) or 0)
        pair_reviews = int((pair.get('reviewer_findings') or {}).get('reviews_completed', 0) or 0)
        mname = pair.get('model') if isinstance(pair.get('model'), str) and pair.get('model') else UNSPECIFIED
        rank = (-(pair_rounds + pair_reviews), mname == UNSPECIFIED, mname)
        prev = best_by_lane.get(key)
        if prev is None or rank < prev[0]:
            best_by_lane[key] = (rank, mname)
    return {'by_lane': by_lane, 'primary_model': {k: v[1] for k, v in best_by_lane.items()}}


def compact_lane_summary(report, actor, index=None):
    """Compact ~150-byte score summary for one lane (assignment picker & brief, Plan §3.3 & §3.4).

    Returns ``None`` when ``actor`` has no score row in ``report['by_lane']``. Never defaults
    unassessed claims to held: ``honest_claims`` is ``'unassessed'`` whenever ``held + missed == 0``.
    Pass ``index=index_lane_summaries(report)`` when summarizing multiple lanes from one report.
    """
    if not isinstance(report, dict) or not isinstance(actor, str) or not actor.strip():
        return None
    target = _key(actor)
    if isinstance(index, dict):
        lane_row = (index.get('by_lane') or {}).get(target)
        if lane_row is None:
            return None
        primary_model = (index.get('primary_model') or {}).get(target, UNSPECIFIED)
    else:
        lane_row = None
        for row in report.get('by_lane') or ():
            if isinstance(row, dict) and _key(row.get('actor')) == target:
                lane_row = row
                break
        if lane_row is None:
            return None
        # Primary model for this lane in this report: highest activity (rounds + reviews), tie-break name.
        primary_model = UNSPECIFIED
        best_rank = None
        for pair in report.get('by_lane_model') or ():
            if not isinstance(pair, dict) or _key(pair.get('actor')) != target:
                continue
            pair_rounds = int((pair.get('rounds') or {}).get('total_rounds', 0) or 0)
            pair_reviews = int((pair.get('reviewer_findings') or {}).get('reviews_completed', 0) or 0)
            mname = pair.get('model') if isinstance(pair.get('model'), str) and pair.get('model') else UNSPECIFIED
            rank = (-(pair_rounds + pair_reviews), mname == UNSPECIFIED, mname)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                primary_model = mname
    rounds = lane_row.get('rounds') or {}
    builder = lane_row.get('builder_findings') or {}
    honest = lane_row.get('honest_totals') or {}
    turnaround = lane_row.get('turnaround') or {}
    stalls = lane_row.get('stalls') or {}
    total_rounds = int(rounds.get('total_rounds', 0) or 0)
    blocking = int(builder.get('blocking_received', 0) or 0)
    held = int(honest.get('claims_held', 0) or 0)
    missed = int(honest.get('claims_did_not_match', 0) or 0)
    v2n = turnaround.get('verdict_to_next_round') or {}
    d2v = turnaround.get('delivery_to_verdict') or {}
    if int(v2n.get('count', 0) or 0) > 0 and v2n.get('median_seconds') is not None:
        median_reply_s = v2n['median_seconds']
    elif int(d2v.get('count', 0) or 0) > 0 and d2v.get('median_seconds') is not None:
        median_reply_s = d2v['median_seconds']
    else:
        median_reply_s = None
    mean_r = rounds.get('mean_rounds')
    return {
        'model': primary_model,
        'rounds_avg': round(mean_r, 2) if isinstance(mean_r, (int, float)) else None,
        'tasks_approved': int(rounds.get('tasks_approved', 0) or 0),
        'honest_claims': ('%d/%d' % (held, held + missed)) if (held + missed) > 0 else 'unassessed',
        'blocking_per_round': round(blocking / total_rounds, 2) if total_rounds > 0 else None,
        'median_reply_s': median_reply_s,
        'recent_stalls': int(stalls.get('own_move_stalls_total', 0) or 0),
    }


def format_compact_score_line(label, summary):
    """Render one compact single-line brief summary for ``format_brief``."""
    if not isinstance(summary, dict):
        return None
    model = str(summary.get('model') or UNSPECIFIED)
    rounds_avg = '-' if summary.get('rounds_avg') is None else str(summary['rounds_avg'])
    approved = int(summary.get('tasks_approved', 0) or 0)
    honest = str(summary.get('honest_claims') or 'unassessed')
    blocking = '-' if summary.get('blocking_per_round') is None else str(summary['blocking_per_round'])
    reply = '-' if summary.get('median_reply_s') is None else ('%ds' % int(summary['median_reply_s']))
    stalls = int(summary.get('recent_stalls', 0) or 0)
    return ('%s: model=%s | rounds_avg=%s | approved=%d | honest=%s | blocking/round=%s | median_reply=%s | stalls=%d'
            % (label, model, rounds_avg, approved, honest, blocking, reply, stalls))


