"""Reserved machine-record comment prefixes and the raw-comment guard.

Raw `comments add` (positional bodies and transported --file/-f/--body-file/
--design-file inputs) must not write bodies that start with a reserved
machine-record prefix. Structured records are written only through their
dedicated operations, which validate chain, ownership and schema before the
single native mutation. Ordinary prose -- including bodies that merely
mention "Kind:" mid-text -- remains valid.

This module is import-safe on all platforms (no fcntl). endpoint.py enforces
it on the contributor `bd` path before any native mutation.
"""
import json
import re

from briefing import PREFIX as CHECKPOINT_PREFIX
from export_requirements import (ACCEPTANCE_PREFIX,
                                 REVISION_PREFIX as REQUIREMENT_PREFIX)
from handoff import (
    COMPLETE_PREFIX as HANDOFF_COMPLETE_PREFIX,
    INTENT_PREFIX as HANDOFF_PREFIX,
    parse_identity as parse_handoff_identity,
)
from lifecycle import PREFIX as LIFECYCLE_PREFIX
from task_assignment import PREFIX as TASK_ASSIGNMENT_PREFIX
from lifecycle_voids import PREFIX as LIFECYCLE_CORRECTION_PREFIX
from requirements import ACCEPTANCE_FIELDS, SHA256_TEXT
from recovery import PREFIX as VOID_PREFIX
from requirement_owner_records import (ACCEPTANCE_PREFIX as OWNER_REQUIREMENT_ACCEPTANCE_PREFIX,
                                       STATE_PREFIX as OWNER_REQUIREMENT_STATE_PREFIX,
                                       REASON_PREFIX as OWNER_REQUIREMENT_STATE_REASON_PREFIX)
from review_workflow import PREFIX as REVIEW_PREFIX, REVERT_PREFIX
RECOMMENDATION_PREFIX = 'Kind: review-recommendation-v1\n'    # review_recommendations.PREFIX (imports this module's peers)
from worker_gate import PREFIX as PLAN_PREFIX, parse_body as parse_plan_body


# The caller-supplied half of the contract acceptance object. `manifest_sha256`
# is bound by the command, never supplied: at record level the bound name is
# `record_sha256` (the accepted revision's content hash), because the hash of a
# whole publication manifest does not exist when a single record is accepted.
ACCEPTANCE_DECISION_FIELDS = tuple(name for name in ACCEPTANCE_FIELDS
                                   if name != 'manifest_sha256')
ACCEPTANCE_SOURCES = ('requirement-apply', 'requirement-backfill')
ACCEPTANCE_RECORD_FIELDS = ('schema_version', 'source', 'id', 'revision',
                            'record_sha256', 'acceptance_state', 'decision',
                            'evidence', 'operator', 'at', 'sha256')


def parse_acceptance_record(body):
    """Return the durable acceptance record iff it passes the full schema.

    Mirror of parse_requirement_record for `Kind: requirement-acceptance-v1`:
    exact canonical bytes, exact field set, a revision binding and a content
    hash, plus the contract's own F3 owner/approver/policy validation for an
    acceptance decision. Only a record the operator acceptance route could
    produce passes, so the raw comment path cannot forge acceptance evidence.
    """
    if not isinstance(body, str) or not body.startswith(ACCEPTANCE_PREFIX):
        return None
    rest = body[len(ACCEPTANCE_PREFIX):]
    try:
        from export_requirements import parse_json
        from requirements import canonical_bytes, content_hash
        record = parse_json(rest)
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict) or set(record) != set(ACCEPTANCE_RECORD_FIELDS):
        return None
    if type(record.get('schema_version')) is not int or record['schema_version'] != 1:
        return None
    if record.get('source') not in ACCEPTANCE_SOURCES:
        return None
    if not isinstance(record.get('id'), str) or not record['id'].strip():
        return None
    revision = record.get('revision')
    digest = record.get('record_sha256')
    if revision is not None and (isinstance(revision, bool)
                                 or not isinstance(revision, int) or revision < 1):
        return None
    if digest is not None and (not isinstance(digest, str)
                               or not SHA256_TEXT.match(digest)):
        return None
    if (revision is None) != (digest is None):
        return None
    if record.get('acceptance_state') not in ('draft', 'accepted'):
        return None
    if not isinstance(record.get('operator'), str) or not record['operator'].strip():
        return None
    if not isinstance(record.get('at'), str) or not record['at'].strip():
        return None
    if record['source'] == 'requirement-apply':
        decision = record.get('decision')
        if revision is None or record.get('evidence') is not None:
            return None
        if not isinstance(decision, dict) or set(decision) != set(ACCEPTANCE_DECISION_FIELDS):
            return None
        try:
            from requirements import _validate_acceptance
            _validate_acceptance(dict(decision, manifest_sha256=digest),
                                 {'sha256': digest})
        except (ValueError, TypeError):
            return None
    else:
        if record.get('decision') is not None:
            return None
        if not isinstance(record.get('evidence'), str) or not record['evidence'].strip():
            return None
    try:
        if content_hash(record) != record.get('sha256'):
            return None
        if canonical_bytes(record).decode() != rest:
            return None
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    return record


def parse_requirement_record(body):
    """Return the requirement record iff it passes the full supported schema.

    Uses the publisher's own record validation (required fields, revision,
    acceptance_state, content hash) plus exact canonical bytes, so only a
    record a legitimate revision write could produce passes.
    """
    if not isinstance(body, str) or not body.startswith(REQUIREMENT_PREFIX):
        return None
    rest = body[len(REQUIREMENT_PREFIX):]
    try:
        from export_requirements import parse_json
        from requirements import canonical_bytes, content_hash
        record = parse_json(rest)
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict) or not {'id', 'revision', 'sha256'} <= set(record):
        return None
    try:
        from requirements import _validate_record, REQUIREMENT_FIELDS, RECORD_FIELDS
        if record.get('key') is not None:
            _validate_record(record, 'revision-comment', has_key=True)
        else:
            _validate_record(record, 'revision-comment', has_key=False)
    except (ValueError, TypeError):
        return None
    if content_hash(record) != record.get('sha256'):
        return None
    if canonical_bytes(record).decode() != rest:
        return None
    return record


def raw_target(args):
    """First non-flag operand after `comments add`, or None if unresolvable.

    Uses the structural parser, so global flags placed before the `add`
    subcommand (`comments --json add TASK BODY`) resolve the same target.
    """
    parts = _comments_parts(args)
    if parts is None or parts[0] != 'add':
        return None
    for token in parts[1]:
        if not isinstance(token, str):
            continue
        if token.startswith('@attachment:'):
            continue
        return token
    return None


def comment_target(args):
    """Resolve the `comments add` target task, or None when unresolvable."""
    return raw_target(args)

# kittrial-5bb.64, the shared slice 0 (tolerant reader) of the accepted designs
# docs/REFERENCE_CATALOG_DESIGN.md (.41), docs/REQUIREMENTS_GATHERING_DESIGN.md
# (.58) and docs/CAPABILITY_INDEX_DESIGN.md (.60). No writer exists yet: the
# prefixes are reserved first, so the later slices' records can never be forged
# through the raw path and a rollback to this kit stays safe. All numeric versions
# are reserved below; a v2 writer still needs its tolerant-reader step (.58 3.8).
REFERENCE_ENTRY_PREFIX = 'Kind: reference-entry-v1\n'
# kittrial-5bb.98: a reference revision whose authority is an attestation (an
# operational fact, not a repository or URL pointer) is version 2 of the entry record.
# A kit before it reads such a revision as an unknown newer record: the entry reads
# `unsupported` (or, when the anchor holds no v1 record at all - a never-accepted
# attested draft - as an anchor with no record yet), and its operator void never
# matches a v2 record (.41 3.8).
REFERENCE_ENTRY_V2_PREFIX = 'Kind: reference-entry-v2\n'
# kittrial-5bb.104: a revision whose authority is a decision issue is version 3, for the
# same reason. Version 3 is meant to be the last bump an authority type needs: a v3
# record whose authority type this kit does not know reads `unsupported` (never
# malformed, never voidable), so a later type can be written inside v3.
REFERENCE_ENTRY_V3_PREFIX = 'Kind: reference-entry-v3\n'
REFERENCE_ACCEPTANCE_PREFIX = 'Kind: reference-acceptance-v1\n'
PROPOSAL_PREFIX = 'Kind: requirement-proposal-v1\n'
PROPOSAL_DISPOSITION_PREFIX = 'Kind: proposal-disposition-v1\n'
CONTRIBUTION_SETTINGS_PREFIX = 'Kind: contribution-settings-v1\n'
CAPABILITY_ENTRY_PREFIX = 'Kind: capability-entry-v1\n'
CAPABILITY_ENTRY_V2_PREFIX = 'Kind: capability-entry-v2\n'
INTERFACE_ENTRY_PREFIX = 'Kind: interface-entry-v1\n'
INTERFACE_ACCEPTANCE_PREFIX = 'Kind: interface-acceptance-v1\n'
INTERFACE_VERIFICATION_PREFIX = 'Kind: interface-verification-v1\n'
CAPABILITY_ACCEPTANCE_PREFIX = 'Kind: capability-acceptance-v1\n'
CAPABILITY_VERIFICATION_PREFIX = 'Kind: capability-verification-v1\n'
CAPABILITY_ALIAS_PREFIX = 'Kind: capability-alias-v1\n'
# kittrial-5bb.126, slice 0 of docs/OPEN_ITEMS_DECISIONS_DESIGN.md (open items, owner
# questions and coordinator decisions). Names only: no writer and no reader exists yet.
# The four prefixes are reserved before any record can be written, so a rollback to
# this kit can never let a raw path plant one (design 11.2).
OPEN_ITEM_PREFIX = 'Kind: open-item-v1\n'
ITEM_RESOLUTION_PREFIX = 'Kind: item-resolution-v1\n'
OWNER_ANSWER_PREFIX = 'Kind: owner-answer-v1\n'
COORDINATOR_DECISION_PREFIX = 'Kind: coordinator-decision-v1\n'
# kittrial-5bb.263 (docs/LANE_BOARD_DESIGN.md). One lane's declared wait state, written
# BESIDE a checkpoint in the same act by the checkpoint writer (lane_state.py). Reserved
# here so the raw `comments add` path can never plant one; deliberately NOT added to
# RECORD_ANCHOR_FAMILIES or RECORD_COMMENT_FAMILIES, so it anchors no row and every
# surface -- an older kit included -- reads it as an ordinary comment.
LANE_STATE_PREFIX = 'Kind: lane-state-v1\n'
# kittrial-5bb.398. The coordinator's clear of a lane's needs-investigation flag. Reserved
# so the raw `comments add` path can never plant one; a clear is honoured only with its
# host journal entry (``<project>/.lane-fault-clears/``), so one planted where the prefix is
# not reserved (an older kit) is inert and the flag stays shown. Not a record-anchor family:
# every surface, an older kit included, reads it as an ordinary comment.
LANE_FAULT_CLEAR_PREFIX = 'Kind: lane-fault-clear-v1\n'
# kittrial-5bb.343. The coordinator's recorded hand-back of an integrated task to
# its assignee. Reserved so the raw `comments add` path can never plant one; the
# record is honoured only with its host journal entry
# (``<project>/.assignee-followons/``), so a reserved-prefix write without one is
# inert even before this guard. Deliberately NOT a record-anchor family: it anchors
# no row and every surface -- an older kit included -- reads it as an ordinary
# comment.
ASSIGNEE_FOLLOWON_PREFIX = 'Kind: assignee-followon-v1\n'
# kittrial-5bb.370 (docs/TASK_FILES_DESIGN.md 2b A). The history record of a file attached to
# a task, and of its withdrawal. Reserved so the raw `comments add` path can never plant one;
# a record is honoured only with its host journal entry under ``<project>/.task-files/records``
# (task_files.py), so one planted where the prefix is not reserved (an older kit) is inert.
# Deliberately NOT record-anchor families: every surface, an older kit included, reads them as
# ordinary comments (design 6).
TASK_FILE_PREFIX = 'Kind: task-file-v1\n'
TASK_FILE_WITHDRAWN_PREFIX = 'Kind: task-file-withdrawn-v1\n'
# kittrial-5bb.407. A person owner's (or a listed operator's) delegation of a decision
# right, written only by the dedicated delegation operation (delegations.py). Reserved so
# the raw `comments add` path can never plant one; honoured only with its host journal
# entry (``<project>/.delegations/``), so one planted where the prefix is not reserved (an
# older kit) grants nothing. Not a record-anchor family: every surface reads it as a comment.
DELEGATION_PREFIX = 'Kind: delegation-v1\n'
# kittrial-5bb.454 r2. An author's attestation of a decision row's exact text, written only by the dedicated operation
# (decision_attest.py). Reserved so the raw `comments add` path can never plant one; honoured only with its host journal
# entry (``<project>/.decision-attests/``). Not a record-anchor family: every surface reads it as a comment.
DECISION_ATTEST_PREFIX = 'Kind: decision-attest-v1\n'
# kittrial-5bb.418 (TRACEABILITY_DESIGN §5.1 step 2). The index of a design document, derived by
# the server from the stored bytes and written by the propose or revise of a design.<scope>
# reference entry (design_documents). Reserved, every version, so no raw `comments add` can plant
# one; acceptance re-derives it from the bytes and refuses when a differing one is on the anchor.
DESIGN_INDEX_PREFIX = 'Kind: design-index-v1\n'
# kittrial-5bb.418 part 2. A `trace --verify` report on a design document (design_documents). Written
# only by `ref verify` (unverified) or `admin.py design-verify` (trusted); reserved in every version.
DESIGN_VERIFICATION_PREFIX = 'Kind: design-verification-v1\n'
# kittrial-5bb.598 Slice 2. Transparent, episode-keyed wait snooze written only by POST
# /v1/projects/{pid}/waiting/snooze (wait_snooze.py) and honoured only with its host journal entry
# in ``<project>/.wait-snoozes/``. Excluded from lane wake markers (SHOULD-5), not hidden from history.
WAIT_SNOOZE_PREFIX = 'Kind: wait-snooze-v1\n'
# kittrial-5bb.598 Slice 3. Server-side wait escalation notice written only by wait-sweep; reserved
# here and excluded from lane wake markers (SHOULD-5).
WAIT_ESCALATION_PREFIX = 'Kind: wait-escalation-v1\n'
# kittrial-5bb.650.4 slice 1 (agent scores). Independent reviewer/coordinator claim-check record,
# its append-only void record, and standards-independent event-time model/harness attribution.
# Deliberately NOT in RECORD_ANCHOR_FAMILIES or RECORD_COMMENT_FAMILIES: older kits ignore them
# cleanly as ordinary comments, and review_workflow chains stay strictly unchanged.
SCORE_ASSESSMENT_PREFIX = 'Kind: score-assessment-v1\n'
SCORE_ASSESSMENT_VOID_PREFIX = 'Kind: score-assessment-void-v1\n'
REVIEW_MODEL_PREFIX = 'Kind: review-model-v1\n'
# kittrial-5bb.670 r9 (r8-s1). Native escape-hatch acceptance audit comment written only by
# admin.py interface-apply / interface-reconcile (interface_records._ensure_escape_hatch_audit_comment).
# Reserved so the raw `comments add` path can never plant or forge one.
JJBP_ESCAPE_HATCH_AUDIT_PREFIX = 'JJBP staging escape-hatch acceptance by '

RESERVED = (
    (TASK_ASSIGNMENT_PREFIX, 'task assignment notice', 'the dedicated coordinate assignment operation'),
    (REVIEW_PREFIX, 'contribution/review record', 'review TASK --file payload.json'),
    (CHECKPOINT_PREFIX, 'task checkpoint', 'checkpoint TASK --file checkpoint.json'),
    (LIFECYCLE_PREFIX, 'lifecycle evidence record', 'lifecycle.py record --file event.json'),
    (LIFECYCLE_CORRECTION_PREFIX, 'host lifecycle correction record',
     'admin.py lifecycle-event-void|lifecycle-event-retract on the coordination host'),
    (REQUIREMENT_PREFIX, 'requirement revision', 'requirement_records.py draft|revise'),
    (ACCEPTANCE_PREFIX, 'requirement acceptance evidence', 'admin.py requirement-apply'),
    (OWNER_REQUIREMENT_ACCEPTANCE_PREFIX, 'owner requirement acceptance evidence', 'the owner requirements page'),
    (OWNER_REQUIREMENT_STATE_PREFIX, 'owner requirement state evidence', 'the owner requirements page'),
    (OWNER_REQUIREMENT_STATE_REASON_PREFIX, 'owner requirement state reason evidence', 'the owner requirements page'),
    (HANDOFF_PREFIX, 'handoff intent', 'handoff TASK --file handoff.json'),
    (HANDOFF_COMPLETE_PREFIX, 'handoff completion', 'handoff TASK --file handoff.json'),
    (PLAN_PREFIX, 'worker plan registration', 'worker_gate.py register'),
    (VOID_PREFIX, 'operator void record', 'admin.py void-record on the coordination host'),
    (REVERT_PREFIX, 'integration revert record', 'admin.py revert-record on the coordination host'),
    (RECOMMENDATION_PREFIX, 'review recommendation', 'review TASK --file payload.json (operation recommend)'),
    (REFERENCE_ENTRY_PREFIX, 'reference catalog entry', 'ref propose|revise'),
    (REFERENCE_ACCEPTANCE_PREFIX, 'reference acceptance evidence', 'admin.py reference-apply'),
    (PROPOSAL_PREFIX, 'requirement proposal', 'proposal submit|revise'),
    (PROPOSAL_DISPOSITION_PREFIX, 'proposal disposition', 'admin.py proposal-review|proposal-decide on the coordination host'),
    (CONTRIBUTION_SETTINGS_PREFIX, 'contribution settings', 'admin.py proposal-settings on the coordination host'),
    (CAPABILITY_ENTRY_PREFIX, 'capability entry', 'capability propose|revise'),
    (CAPABILITY_ENTRY_V2_PREFIX, 'capability entry', 'capability propose|revise'),
    (INTERFACE_ENTRY_PREFIX, 'interface entry', 'interface propose|revise'),
    (INTERFACE_ACCEPTANCE_PREFIX, 'interface acceptance', 'admin.py interface-apply'),
    (INTERFACE_VERIFICATION_PREFIX, 'interface compatibility verification', 'admin.py interface-verify'),
    (CAPABILITY_ACCEPTANCE_PREFIX, 'capability acceptance evidence', 'admin.py capability-apply'),
    (CAPABILITY_VERIFICATION_PREFIX, 'capability verification', 'capability check --record (capability verify)'),
    (CAPABILITY_ALIAS_PREFIX, 'capability alias', 'capability propose-alias|alias-reject'),
    (OPEN_ITEM_PREFIX, 'open item', 'items add|revise|block|unblock|resolve|reopen or questions ask'),
    (ITEM_RESOLUTION_PREFIX, 'open item resolution', 'items resolve|reopen or questions answer'),
    (OWNER_ANSWER_PREFIX, 'owner answer', 'questions answer on the coordination host or in the web interface'),
    (COORDINATOR_DECISION_PREFIX, 'coordinator decision',
     'decisions record on the coordination host or in the web interface'),
    (LANE_STATE_PREFIX, 'lane state', 'checkpoint TASK --file checkpoint.json (the lane_state key)'),
    (LANE_FAULT_CLEAR_PREFIX, 'lane fault clear', 'coordinator fault-clear on the coordination host'),
    (ASSIGNEE_FOLLOWON_PREFIX, 'assignee follow-on record',
     'coordinator followon on the coordination host or the web route'),
    (TASK_FILE_PREFIX, 'task file record', 'the task files route (PUT /v1/projects/PID/tasks/TID/files)'),
    (TASK_FILE_WITHDRAWN_PREFIX, 'task file withdrawal record',
     'the task files route (POST /v1/projects/PID/tasks/TID/files/SHA256/withdraw)'),
    (DELEGATION_PREFIX, 'delegation record',
     "the delegations route (a person owner's web session) or admin.py delegation-record on the "
     'coordination host'),
    (DECISION_ATTEST_PREFIX, 'decision attestation',
     "the attest route (POST /v1/projects/PID/decisions/ID/attest, the author's own web session or agent) or "
     'admin.py decision-attest on the coordination host'),
    (DESIGN_INDEX_PREFIX, 'design document index',
     'ref propose|revise of a design.<scope> entry with its document (the server writes the index)'),
    (DESIGN_VERIFICATION_PREFIX, 'design document verification',
     'trace --verify --record (ref verify) or admin.py design-verify on the coordination host'),
    (WAIT_SNOOZE_PREFIX, 'wait snooze record',
     'the waiting snooze route (POST /v1/projects/PID/waiting/snooze)'),
    (WAIT_ESCALATION_PREFIX, 'wait escalation record',
     'admin.py wait-sweep on the coordination host'),
    (SCORE_ASSESSMENT_PREFIX, 'score claim-check assessment',
     'scores assess TASK --file assessment.json or review TASK --file payload.json'),
    (SCORE_ASSESSMENT_VOID_PREFIX, 'score claim-check void',
     'scores void TASK --file void.json'),
    (REVIEW_MODEL_PREFIX, 'review model attribution record',
     'review TASK --file payload.json (with declared_model / declared_tool)'),
    (JJBP_ESCAPE_HATCH_AUDIT_PREFIX, 'JJBP staging escape-hatch acceptance audit',
     'admin.py interface-apply or admin.py interface-reconcile on the coordination host'),
)

PREFIXES = tuple(prefix for prefix, _, _ in RESERVED)

# Every version of the record kinds is reserved, not only v1 (kittrial-5bb.64
# review item `smaller` b): otherwise a raw `Kind: capability-entry-v7` would be
# writable and then hidden. A later writer of vN ships its own tolerant-reader step.
_RECORD_KIND_RESERVATIONS = {
    'task-assignment': ('task assignment notice', 'the dedicated coordinate assignment operation'),
    'lifecycle-event-correction': ('host lifecycle correction record',
                                  'admin.py lifecycle-event-void|lifecycle-event-retract on the coordination host'),
    'reference-entry': ('reference catalog entry', 'ref propose|revise'),
    'reference-acceptance': ('reference acceptance evidence', 'admin.py reference-apply'),
    'requirement-proposal': ('requirement proposal', 'proposal submit|revise'),
    'proposal-disposition': ('proposal disposition', 'admin.py proposal-review|proposal-decide on the coordination host'),
    'contribution-settings': ('contribution settings', 'admin.py proposal-settings on the coordination host'),
    'capability-entry': ('capability entry', 'capability propose|revise'),
    'capability-acceptance': ('capability acceptance evidence', 'admin.py capability-apply'),
    'capability-verification': ('capability verification', 'capability check --record (capability verify)'),
    'interface-verification': ('interface compatibility verification', 'admin.py interface-verify'),
    'capability-alias': ('capability alias', 'capability propose-alias|alias-reject'),
    'review-recommendation': ('review recommendation', 'review TASK --file payload.json (operation recommend)'),
    'open-item': ('open item', 'items add|revise|block|unblock|resolve|reopen or questions ask'),
    'item-resolution': ('open item resolution', 'items resolve|reopen or questions answer'),
    'owner-answer': ('owner answer', 'questions answer on the coordination host or in the web interface'),
    'coordinator-decision': ('coordinator decision',
                             'decisions record on the coordination host or in the web interface'),
}
# Reserve all versions of EVERY declared envelope, including kinds whose only
# reader is currently v1. A rolled-back kit must not admit future structured text.
for _prefix, _kind, _operation in RESERVED:
    _versioned = re.fullmatch(r'Kind: ([a-z][a-z-]*?)(?:-v[0-9]+|\.)\n', _prefix)
    if _versioned:
        _RECORD_KIND_RESERVATIONS.setdefault(_versioned.group(1), (_kind, _operation))

_RECORD_KIND_ANY_VERSION = re.compile(
    r'Kind: (%s)-v[0-9]+\n' % '|'.join(re.escape(kind) for kind in _RECORD_KIND_RESERVATIONS))


# ---------------------------------------------------------------------------
# Structural bd argv parsing.
#
# bd (cobra/pflag) accepts global flags before the subcommand, so
# `comments --json add TASK BODY`, `comments -q add ...`, `comments -v add ...`
# and `comments --sandbox add ...` are all valid. The old guard assumed
# args[1] == 'add', so those orderings hid the body from the reserved-prefix
# check and a forged machine record was written. The tokenizer below locates
# the subcommand regardless of preceding global flags. Unrecognized flags make
# the structure ambiguous (an unknown value-taking flag could consume the
# apparent subcommand or body), so a `comments` invocation that contains one
# fails closed before any native write.
#
# Flag inventory verified against the pinned bd 1.2.2 help output:
#   global:  --actor --db -C/--directory --dolt-auto-commit --global
#            --ignore-schema-skew --json --profile -q/--quiet --readonly
#            --sandbox -v/--verbose -h/--help
#   comments add: -a/--author -f/--file -h/--help
# `--local-time` is retained as a tolerated legacy spelling (bd 1.2.2 rejects
# it natively, so no write results).
# ---------------------------------------------------------------------------

BD_GLOBAL_BOOL_FLAGS = {
    '--json', '--quiet', '-q', '--verbose', '-v', '--global',
    '--ignore-schema-skew', '--readonly', '--sandbox', '--profile',
    '--help', '-h', '--local-time',
}
BD_GLOBAL_VALUE_FLAGS = {
    '--actor', '--db', '--directory', '-C', '--dolt-auto-commit',
}
BD_COMMENT_ADD_BOOL_FLAGS = {'--help', '-h'}
BD_COMMENT_ADD_VALUE_FLAGS = {'--author', '-a', '--file', '-f'}

# Short flags that take a value (pflag allows -xVALUE and -x=VALUE).
BD_SHORT_VALUE_FLAGS = frozenset('afC')
BD_SHORT_BOOL_FLAGS = frozenset('hqv')

# Per-command shorthand inventory, verified against the pinned bd 1.2.2 help
# output. A `bool` shorthand never takes a value; a `value` shorthand consumes
# the rest of the cluster (`-n5`) or the next argv token (`-n 5`). A shorthand
# not listed for the command is ambiguous and fails closed, so an unknown
# boolean shorthand can no longer smuggle an operator-only shorthand such as
# `-C` past the guard (`list -rC`, `ready -uC`).
BD_GLOBAL_SHORT_FLAGS = {'C': 'value', 'h': 'bool', 'q': 'bool',
                         'v': 'bool', 'V': 'bool'}
# `bd dep` has subcommands whose own shorthand inventories differ from the
# parent: `-b/--blocks` exists only on the parent (`bd dep <id> --blocks <id>`),
# `-t` is --type on add/list and `-d` is --max-depth on tree. Keying the whole
# command to the parent table refused every one of those legitimate short forms
# (kittrial-5bb.30). Verified against the pinned bd 1.2.2 help output, including
# native rejection of `-b` on `dep add`/`dep list`
# (`unknown shorthand flag: 'b' in -b`).
BD_DEP_PARENT_SHORT_FLAGS = {'b': 'value', 'h': 'bool'}
BD_DEP_SUBCOMMAND_ALIASES = {
    'add': 'add', 'cycles': 'cycles', 'list': 'list', 'relate': 'relate',
    'remove': 'remove', 'rm': 'remove', 'tree': 'tree',
    'unrelate': 'unrelate',
}
# `bd dep` long flags that take a value; used only to skip the value while
# locating the subcommand token.
BD_DEP_VALUE_LONG_FLAGS = {
    '--blocks', '--blocked-by', '--depends-on', '--file', '--type',
    '--direction', '--format', '--max-depth', '--status',
}
BD_COMMAND_SHORT_FLAGS = {
    'comments': {'add': {'a': 'value', 'f': 'value', 'h': 'bool'}},
    'list': {'a': 'value', 'l': 'value', 'n': 'value', 'p': 'value',
             'r': 'bool', 's': 'value', 't': 'value', 'w': 'bool'},
    'show': {'w': 'bool'},
    'ready': {'a': 'value', 'l': 'value', 'n': 'value', 'p': 'value',
              's': 'value', 't': 'value', 'u': 'bool'},
    'search': {'a': 'value', 'l': 'value', 'n': 'value', 's': 'value',
               't': 'value', 'r': 'bool'},
    'count': {'a': 'value', 'l': 'value', 'p': 'value', 's': 'value',
              't': 'value'},
    'create': {'a': 'value', 'd': 'value', 'e': 'value', 'f': 'value',
               'l': 'value', 'p': 'value', 't': 'value'},
    'update': {'a': 'value', 'd': 'value', 'e': 'value', 'p': 'value',
               's': 'value', 't': 'value'},
    'close': {'f': 'bool', 'r': 'value'},
    'reopen': {'r': 'value'},
    'dep': {
        'add': {'t': 'value', 'h': 'bool'},
        'cycles': {'h': 'bool'},
        'list': {'t': 'value', 'h': 'bool'},
        'relate': {'h': 'bool'},
        'remove': {'h': 'bool'},
        'tree': {'d': 'value', 'h': 'bool'},
        'unrelate': {'h': 'bool'},
    },
    'state': {},
    'lint': {'s': 'value', 't': 'value'},
}


def _short_flag_table(command, subcommand=None):
    """Shorthand table for a bd command, or None without command context.

    Without command context callers get the conservative command-agnostic
    union (`a`/`f`/`C` are operator-only), which is what the helper tests
    exercise. With command context the command's own inventory is used; for
    `comments` and `dep` the subcommand selects the inventory, and a `dep`
    invocation without a subcommand (`bd dep <id> --blocks <id>`) gets the
    parent table where `-b` lives.
    """
    if command is None:
        return None
    table = dict(BD_GLOBAL_SHORT_FLAGS)
    if command == 'comments':
        table.update(BD_COMMAND_SHORT_FLAGS['comments'].get(subcommand) or {})
    elif command == 'dep':
        if subcommand is None:
            table.update(BD_DEP_PARENT_SHORT_FLAGS)
        else:
            table.update(BD_COMMAND_SHORT_FLAGS['dep'].get(subcommand)
                         or BD_DEP_PARENT_SHORT_FLAGS)
    else:
        table.update(BD_COMMAND_SHORT_FLAGS.get(command) or {})
    return table


def _joined_value(rest):
    """The value of a short flag that has ``rest`` joined to its letter: one ``=`` before a value is dropped.

    bd (pflag) drops it only when something follows it, so ``-t=x`` has the value ``x``, and ``-t==`` and ``-t=`` have
    ``=``. A flag with something joined never takes the next argument.
    """
    return rest[1:] if len(rest) > 1 and rest[0] == '=' else rest


#: The flags without a value that `bd dep` and `bd comments` know before the subcommand is found. --help is not among
#: them: bd adds it to a command only when it runs it.
_BOOL_FLAGS_BEFORE_A_SUBCOMMAND = (BD_GLOBAL_BOOL_FLAGS - {'--help', '-h'}) | {'--no-cycle-check'}


def _subcommand_word(args):
    """The word bd takes for the subcommand of ``args[0]``, or None when it finds none.

    bd (cobra) looks for it before it knows the flags of the subcommand: a long flag without ``=``, or a dash and one
    letter, takes the next argument with it unless it is a flag known to have no value. So `add` is the subcommand in
    `dep -t list add A B` and in `comments -h A add TEXT`. An empty argument and a lone dash are passed over.
    A token such as `-=x` names no flag and bd refuses it: None.
    """
    index = 1
    while index < len(args):
        token = args[index]
        index += 1
        if not isinstance(token, str) or token == '':
            continue
        if token == '--' or token.startswith('-='):
            return None
        if not token.startswith('-'):
            return token
        if '=' not in token and (len(token) == 2 or token.startswith('--')) \
                and token not in _BOOL_FLAGS_BEFORE_A_SUBCOMMAND:
            index += 1
    return None


def _dep_subcommand(args):
    """Alias-normalized subcommand of a `bd dep` invocation, or None.

    `bd dep <issue-id> --blocks <id>` puts a positional issue ID where a
    subcommand would be, so an operand that is not a known subcommand resolves
    to None: the parent table, the only place `-b` is defined. Flag values are
    consumed as bd consumes them (``_subcommand_word``), so a value cannot be
    mistaken for the subcommand.
    """
    return BD_DEP_SUBCOMMAND_ALIASES.get(_subcommand_word(args))


def _bd_command_context(args):
    """Best-effort (command, subcommand) for a bd argv list.

    The endpoint only reaches the guard after `args[0] in ALLOWED`, so the
    command is the first token. Transported `@attachment:` tokens are skipped
    while resolving the `comments` subcommand because the endpoint expands them
    into file flags in place.
    """
    command = args[0] if args and isinstance(args[0], str) else None
    subcommand = None
    if command == 'comments':
        for token in args[1:]:
            if (isinstance(token, str) and not token.startswith('-')
                    and not token.startswith('@attachment:')):
                subcommand = token
                break
    elif command == 'dep':
        subcommand = _dep_subcommand(args)
    return command, subcommand


def _classify_bd_flag(token):
    """Classify a bd flag token as ('value'|'bool', attached) or None.

    `attached` is True when the value is joined to the flag (`-aX`, `-a=X`,
    `--author=X`); otherwise the next argv token is the flag's value.
    """
    if token.startswith('--'):
        name, sep, _ = token.partition('=')
        if name in BD_GLOBAL_VALUE_FLAGS or name in BD_COMMENT_ADD_VALUE_FLAGS:
            return ('value', bool(sep))
        if name in BD_GLOBAL_BOOL_FLAGS or name in BD_COMMENT_ADD_BOOL_FLAGS:
            return ('bool', bool(sep))
        return None
    body = token[1:]
    if not body:
        return None
    end = body.find('=')
    if end != -1:
        chars, attached = body[:end], True
        if not chars:
            return None                 # `-=x` names no flag, and bd refuses it
    else:
        chars, attached = body, False
    for index, ch in enumerate(chars):
        if ch in BD_SHORT_VALUE_FLAGS:
            return ('value', attached or index < len(chars) - 1)
        if ch in BD_SHORT_BOOL_FLAGS:
            continue
        return None
    return ('bool', attached)


def _tokenize_bd_args(args):
    """Split argv into ('positional'|'flag'|'unknown', token) pairs.

    Known flag values are consumed so they are never mistaken for operands;
    `--` ends flag parsing exactly as pflag does.
    """
    tokens = []
    end_of_flags = False
    index = 0
    while index < len(args):
        token = args[index]
        if not isinstance(token, str):
            index += 1
            continue
        if end_of_flags:
            tokens.append(('positional', token))
            index += 1
            continue
        if token == '--':
            end_of_flags = True
            index += 1
            continue
        if len(token) > 1 and token.startswith('-'):
            spec = _classify_bd_flag(token)
            if spec is None:
                tokens.append(('unknown', token))
                index += 1
                continue
            kind, attached = spec
            tokens.append(('flag', token))
            index += 2 if kind == 'value' and not attached else 1
            continue
        tokens.append(('positional', token))
        index += 1
    return tokens


def _comments_parts(args):
    """Return (subcommand, operands) for a bd `comments` invocation.

    `operands` are the positional tokens after the subcommand, with flag
    values removed. Returns None when this is not a `comments` command.
    Raises ValueError when an unrecognized flag, or a transported attachment
    placed before the subcommand, could hide the subcommand or body
    (ambiguous), so no native write can be reached.

    The endpoint expands `@attachment:k` into its file flag in place, so an
    attachment before the subcommand becomes `comments --file PATH add TASK`,
    an ordering cobra accepts. That hid the body from the guard, so it is
    refused outright; attachments belong after the subcommand.
    """
    if not isinstance(args, list):
        return None
    tokens = _tokenize_bd_args(args)
    positional = [i for i, (kind, _) in enumerate(tokens) if kind == 'positional']
    if not positional or tokens[positional[0]][1] != 'comments':
        return None
    subcommand = None
    sub_index = None
    before = []
    after = []
    for index in positional[1:]:
        token = tokens[index][1]
        if subcommand is None:
            if isinstance(token, str) and token.startswith('@attachment:'):
                before.append(token)
                continue
            subcommand = token
            sub_index = index
        else:
            after.append(token)
    if before:
        raise ValueError(
            'Refusing comments request: attachment transport %r placed before '
            'the subcommand would expand to a file flag ahead of %r, hiding '
            'the body from the reserved-prefix guard; no native write was '
            'attempted. Place attachments after the subcommand.'
            % (before[0], subcommand))
    if subcommand != 'add' and _subcommand_word(args) == 'add':
        raise ValueError(
            'Refusing comments request: a flag before the subcommand hides '
            '`add` from this interface; no native write was attempted. Place '
            'flags after `add`.')
    unknown = [token for kind, token in tokens if kind == 'unknown']
    if subcommand is None:
        if unknown:
            raise ValueError(
                'Refusing comments request: ambiguous flag %r before native '
                'write; the bd command could not be parsed structurally.'
                % (unknown[0],))
        return (None, [])
    before_subcommand = [
        token for i, (kind, token) in enumerate(tokens)
        if kind == 'unknown' and i < sub_index
    ]
    if before_subcommand or (subcommand == 'add' and unknown):
        raise ValueError(
            'Refusing comments request: ambiguous flag %r before native '
            'write; the bd command could not be parsed structurally.'
            % ((before_subcommand or unknown)[0],))
    return (subcommand, after)


# Operator-only flags: identity/connection/file configuration that a
# contributor must not set. Matched in every pflag spelling, including the
# short form (`-a`), joined value (`-aX`, `-C/tmp`), and `=value`
# (`-a=X`, `--author=X`), plus boolean clusters (`-qa`).
OPERATOR_ONLY_LONG_FLAGS = {
    '--directory', '--db', '--repo', '--global', '--actor', '--author',
    '--profile', '--graph', '--config', '--metadata',
}
OPERATOR_ONLY_FILE_FLAGS = {'--file', '--body-file', '--design-file', '--reason-file'}
OPERATOR_ONLY_SHORT_VALUE = {'a': '--author', 'C': '--directory', 'f': '--file'}


def operator_only_flag(token, command=None, subcommand=None):
    """Canonical operator-only flag name for an argv token, or None.

    With command context the command's real shorthand inventory is used, so
    `-a` is --author for `comments add` but --assignee for
    list/ready/search/count/create/update, `-f` is --file for comments/create
    but --force for close, and a shorthand unknown to the command fails closed
    instead of hiding a later `-C`. Without command context every
    operator-only short spelling is refused. Joined, `=value` and clustered
    spellings are all covered (`-a`, `-aX`, `-a=X`, `--author=X`, `-qa`,
    `-C/tmp`, `-rC`).
    """
    if not isinstance(token, str) or len(token) < 2 or not token.startswith('-'):
        return None
    if token.startswith('--'):
        name = token.partition('=')[0]
        if name in OPERATOR_ONLY_LONG_FLAGS or name in OPERATOR_ONLY_FILE_FLAGS:
            return name
        return None
    body = token[1:]
    end = body.find('=')
    chars = body[:end] if end != -1 else body
    if not chars:
        return token                    # `-=x` names no flag: ambiguous, as an unknown shorthand
    table = _short_flag_table(command, subcommand)
    for ch in chars:
        if table is None:
            if ch in OPERATOR_ONLY_SHORT_VALUE:
                spec = 'value'
            elif ch in BD_SHORT_BOOL_FLAGS:
                spec = 'bool'
            else:
                spec = None
        else:
            spec = table.get(ch)
        if spec is None:
            # Unknown shorthand for this command: ambiguous. Fail closed so an
            # unknown boolean cannot smuggle a later operator-only shorthand.
            return token
        if ch == 'C':
            return '--directory'
        if ch == 'a' and (command is None
                          or (command == 'comments' and subcommand == 'add')):
            return '--author'
        if ch == 'f' and (command is None or command in ('comments', 'create')):
            return '--file'
        if spec == 'bool':
            continue
        # A value-taking shorthand consumes the rest of the cluster (or the
        # next token): the following characters are its value, not flags.
        break
    return None


def operator_only_in_args(args):
    """First operator-only flag in an argv list, or None.

    `--` ends flag parsing exactly as in bd/pflag, so operands after it are
    ordinary body text, not flags. Command context selects the real shorthand
    inventory so `-a`/`-f` mean the command's own flags and an unknown
    shorthand fails closed.
    """
    if not isinstance(args, list):
        return None
    command, subcommand = _bd_command_context(args)
    end_of_flags = False
    for token in args:
        if token == '--':
            end_of_flags = True
            continue
        if end_of_flags:
            continue
        name = operator_only_flag(token, command, subcommand)
        if name is not None:
            return name
    return None


def _raw_file_flag_token(token, command, subcommand):
    """File-flag name for one raw server-path token, or None.

    Long file spellings are refused everywhere. `-f` is a file flag only where
    bd defines it as --file (`comments add` and `create`); on `close` it is
    --force, and treating the bare token as a path refused a legitimate
    force-close (kittrial-5bb.30). A shorthand unknown to the command is
    ambiguous and returns the token, matching operator_only_flag().
    """
    if not isinstance(token, str) or len(token) < 2 or not token.startswith('-'):
        return None
    if token.startswith('--'):
        name = token.partition('=')[0]
        return name if name in OPERATOR_ONLY_FILE_FLAGS else None
    body = token[1:]
    end = body.find('=')
    chars = body[:end] if end != -1 else body
    if not chars:
        return token
    table = _short_flag_table(command, subcommand)
    for ch in chars:
        if ch == 'f' and (command is None or command in ('comments', 'create')):
            return '--file'
        spec = None if table is None else table.get(ch)
        if spec is None:
            return token
        if spec == 'bool':
            continue
        # A value-taking shorthand consumes the rest of the cluster.
        break
    return None


def raw_file_flag_in_args(args):
    """First raw server-side file-path flag in an argv list, or None.

    Command-aware replacement for endpoint's legacy `token in FILE_FLAGS`
    membership test, so `-f` means --force on `close` instead of a raw path.
    `--` ends flag parsing as in bd/pflag.
    """
    if not isinstance(args, list):
        return None
    command, subcommand = _bd_command_context(args)
    end_of_flags = False
    for token in args:
        if token == '--':
            end_of_flags = True
            continue
        if end_of_flags:
            continue
        name = _raw_file_flag_token(token, command, subcommand)
        if name is not None:
            return name
    return None


# ---------------------------------------------------------------------------
# Reserved coordination label namespaces.
#
# coordination.py writes `request:<request_id hash>` and
# `request-content:<content digest>` through its own internal run path. The raw
# contributor bd path must not be able to plant, replace or remove them: a
# planted `request:<hash>` label blocks a known request_id ("Native request
# content mismatch") and planting both labels can reconcile a victim
# create-child to an attacker issue. Reads (`list -l request:...`) stay usable
# because only the create/update label-writing flags are inspected.
#
# requirement_records.py is the only writer of the controlled requirement type
# and state labels (`requirement`, `brd-section`, `requirement:draft`,
# `requirement:accepted`). The raw path must not be able to accept a record
# (`update X --add-label requirement:accepted`) or flip its type label, so
# `requirement:` joins the reserved prefixes and the two type labels are
# reserved exactly.
#
# The same namespace feeds BOTH checks: the label-*value* check below and the
# read-before-write guard (`first_reserved_label`, endpoint._guard_reserved_labels).
# Extending it here therefore closes the two routes that do not name a reserved
# value: `create --parent X` inheriting `requirement`/`requirement:accepted`
# from a labelled parent (kittrial-pth.26 review P1), and `update X --set-labels`
# replacing the labels of a record that currently holds them (review P2). One
# guard, not a second parallel one.
# ---------------------------------------------------------------------------

# kittrial-5bb.64 adds the label PREFIXES of .41 (3.7), .58 (3.7) and .60 (3.1);
# `reference-key:` does not begin with `reference:`, so each is listed. The exact
# record type labels (`reference`, `proposal`, `contribution-settings`, `capability`)
# are deliberately NOT value-reserved: a project may already use them as ordinary
# labels (live: jjbp-j03.20 carries jjbp's own `proposal`). They are protected only on
# a real record anchor - a row that also carries a v1 record comment of the same
# family (see is_record_anchor) - where endpoint._guard_reserved_labels refuses
# replacing or removing its labels.
# kittrial-5bb.126 adds `open-item:`, the item anchor's state labels (open items design
# 5); the family label `open-item` itself is exact and not value-reserved, for the
# reason above. `admin.py open-item-label-check` lists the projects already using
# either before a later slice turns writes on.
RESERVED_LABEL_PREFIXES = ('request:', 'request-content:', 'requirement:',
                           'reference:', 'reference-key:', 'proposal:', 'proposal-key:',
                           'capability:', 'capability-key:', 'interface:', 'interface-key:', 'open-item:')
# `gt:slot` marks a project's merge slot (coordination.MERGE_SLOT_LABEL). One
# `--remove-label gt:slot` by a contributor put the slot back among claimable work
# and a claim then jammed it (kittrial-5bb.113 review), so no contributor adds,
# removes or replaces it on any row.
MERGE_SLOT_LABEL = 'gt:slot'
# `delegation` marks a decision issue that carries delegation records (kittrial-5bb.407);
# only the delegation operation adds it, so a contributor cannot fake or hide the listing.
RESERVED_EXACT_LABELS = frozenset({'requirement', 'brd-section', MERGE_SLOT_LABEL, 'delegation'})
# Every label-writing spelling accepted by the pinned bd 1.2.2, verified by
# driving the binary (`bd create --help` / `bd update --help` plus a behaviour
# probe of each candidate). `create` accepts the UNDOCUMENTED `--label` alias of
# `--labels` (it is hidden from --help; bd 1.2.2 review item hidden-label-alias),
# so a table built from --help alone missed `create --label requirement`.
# `--tag`/`--tags`, `--add-labels`, `--set-label` and `--remove-labels` are NOT
# bd 1.2.2 flags (`unknown flag`); `-l` and `--label(s)` are the only create
# spellings and `--add-label`/`--set-labels`/`--remove-label` the only update
# spellings. An unknown create/update flag still fails closed through
# unresolved_bd_flags()/label_guard_request(), so a future hidden alias cannot
# silently reopen this route.
LABEL_WRITE_FLAGS = {
    'create': {'--labels', '--label', '-l'},
    'update': {'--add-label', '--set-labels', '--remove-label'},
}


#: The id flag bd reads as a list. The other flags that name rows are plain strings to bd, not lists, and quotes in
#: them are part of the id: ``_id_pieces``.
ID_LIST_FLAGS = ('--deps',)
#: One entry of a list value: in double quotes, where a doubled quote is one quote, or without any quote.
_LIST_ENTRY = re.compile(r'"((?:[^"]|"")*)"|([^",]*)')


class UnreadableList(ValueError):
    """A list flag's value that cannot be read for certain; ``reason`` is the sentence without its end."""

    def __init__(self, flag, value):
        value = value if isinstance(value, str) else repr(value)
        self.reason = ('the value of %s cannot be read for certain as a list: %s; give one %s for each flag, without '
                       'quotes or line breaks' % (flag, json.dumps(value[:80], ensure_ascii=True),
                                                  'id' if flag in ID_LIST_FLAGS else 'label'))
        super().__init__('Refusing this command: %s. Nothing was written.' % self.reason)


def list_flag_values(flag, value):
    """The entries bd reads from one value of a list flag, spaces kept, or raise ``UnreadableList``.

    The one reader of such a value for every check (kittrial-rtuv). bd's flag parser (pflag StringSlice) takes the
    value as CSV with Go's encoding/csv: a comma separates; an entry may stand in double quotes, a doubled quote
    inside them is one quote, and only a comma or the end may follow the closing one; a quote anywhere else is an
    error; an empty value has no entry. Of a value with several lines it keeps the first that is not empty. A line
    break is refused here instead: what bd would drop is not what the caller wrote. Python's csv module is not
    used, because it accepts a quote inside an unquoted entry, one after a space among them. None, a flag without
    its value, has no entry; anything else that is not text is refused.
    """
    if value is None or value == '':
        return []
    if not isinstance(value, str):
        raise UnreadableList(flag, value)
    if '\n' in value or '\r' in value:
        raise UnreadableList(flag, value)
    if '"' not in value:
        return value.split(',')
    entries, position = [], 0
    while True:
        found = _LIST_ENTRY.match(value, position)
        quoted, plain = found.groups()
        entries.append(plain if quoted is None else quoted.replace('""', '"'))
        position = found.end()
        if position == len(value):
            return entries
        if value[position] != ',':
            raise UnreadableList(flag, value)
        position += 1


#: The other names bd takes for a type, in any case, and the type it stores. Every other name it takes as written.
_TYPE_ALIASES = {'dec': 'decision', 'adr': 'decision', 'feat': 'feature', 'enhancement': 'feature'}


def stored_type(value):
    """The issue type bd stores for the ``--type`` a caller gave; a name bd refuses comes back as it is."""
    return _TYPE_ALIASES.get(value.lower(), value) if isinstance(value, str) else value


def _label_values(args):
    """(flag, value) of each create/update label flag in an argv list, found by the shared scan (``_bd_scan``)."""
    command = args[0] if args and isinstance(args[0], str) else None
    if command not in LABEL_WRITE_FLAGS:
        return []
    flags, _, _ = _bd_scan(args, command)
    return [(name, value) for name, value in flags if name in LABEL_WRITE_FLAGS[command] and isinstance(value, str)]


def reserved_label(label):
    """The label's own text when it sits in a reserved namespace, else None.

    One predicate shared by the value check (`reserved_label_in_args`) and the
    read-before-write guard (`first_reserved_label`), so a namespace extended
    here is enforced on every route at once. `requirement`/`brd-section` are
    reserved exactly; `requirement:draft`/`requirement:accepted` and the
    request namespaces are reserved by prefix.
    """
    if not isinstance(label, str):
        return None
    if label in RESERVED_EXACT_LABELS:
        return label
    for prefix in RESERVED_LABEL_PREFIXES:
        if label.startswith(prefix):
            return label
    return None


# ---------------------------------------------------------------------------
# The shared hidden-surface predicate (kittrial-5bb.64; .41 6.0, .58 8.5, .60 8).
#
# A row is a record anchor when it carries one of the type labels below, and a
# comment is a record comment when its body starts with one of the family
# prefixes, in ANY version: an unknown newer `Kind: <family>-vN` is hidden the
# same way and never fails a read. Every surface of the shared ten-surface list
# applies these two predicates and nothing else, so a later slice that adds a
# record kind extends one table.
# ---------------------------------------------------------------------------

# Each record type label and the v1 record prefixes that make a row carrying it an
# anchor. The first record a writer slice posts on a new anchor is one of these.
RECORD_ANCHOR_FAMILIES = {
    'reference': (REFERENCE_ENTRY_PREFIX, REFERENCE_ENTRY_V2_PREFIX, REFERENCE_ENTRY_V3_PREFIX,
                  REFERENCE_ACCEPTANCE_PREFIX),
    'proposal': (PROPOSAL_PREFIX, PROPOSAL_DISPOSITION_PREFIX),
    'contribution-settings': (CONTRIBUTION_SETTINGS_PREFIX,),
    'interface': (INTERFACE_ENTRY_PREFIX, INTERFACE_ACCEPTANCE_PREFIX, INTERFACE_VERIFICATION_PREFIX),
    'capability': (CAPABILITY_ENTRY_PREFIX, CAPABILITY_ENTRY_V2_PREFIX, CAPABILITY_ACCEPTANCE_PREFIX,
                   CAPABILITY_VERIFICATION_PREFIX, CAPABILITY_ALIAS_PREFIX),
    # kittrial-5bb.126. There is deliberately no family for coordinator-decision: its
    # native decision issue is a real work item and stays visible; only the comment hides.
    'open-item': (OPEN_ITEM_PREFIX, ITEM_RESOLUTION_PREFIX, OWNER_ANSWER_PREFIX),
}
RECORD_ANCHOR_LABELS = frozenset(RECORD_ANCHOR_FAMILIES)
RECORD_COMMENT_FAMILIES = ('Kind: reference-', 'Kind: requirement-proposal-',
                           'Kind: proposal-disposition-', 'Kind: contribution-settings-',
                           'Kind: capability-', 'Kind: interface-', 'Kind: open-item-', 'Kind: item-resolution-',
                           'Kind: owner-answer-', 'Kind: coordinator-decision-', 'Kind: design-index-',
                           'Kind: design-verification-')
# kittrial-5bb.469 item 2. Lookalikes of the delegation and attestation prefixes that carry no newline
# (`Kind: delegation-v1` alone, `-vx`, `Kind: decision-attest-`) are refused on the raw write path
# by reserved_match ONLY. They are deliberately NOT in RECORD_COMMENT_FAMILIES: that list also hides
# matching comments from history (is_record_comment), and real delegation and attestation records
# must stay visible as comments.
RESERVED_LOOKALIKE_FAMILIES = ('Kind: delegation-', 'Kind: decision-attest-',
                               'Kind: wait-snooze-', 'Kind: wait-escalation-')


def is_wait_meta_comment(text):
    """True for wait-snooze and wait-escalation records (excluded from lane wake markers, SHOULD-5)."""
    return isinstance(text, str) and (
        text.startswith(WAIT_SNOOZE_PREFIX) or text.startswith(WAIT_ESCALATION_PREFIX)
    )
_RECORD_KIND = re.compile(r'Kind: ([a-z][a-z-]*?)-v([1-9][0-9]{0,5})\n')
# Versions after 1 that this kit reads, as (kind, version).
SUPPORTED_LATER_VERSIONS = frozenset({('reference-entry', 2), ('reference-entry', 3), ('capability-entry', 2)})


def carries_record_label(row):
    """True when a row carries a record type label, so a surface that read it
    without comments must fetch them before it can decide is_record_anchor."""
    labels = row.get('labels') if isinstance(row, dict) else None
    return isinstance(labels, (list, tuple)) and any(
        isinstance(label, str) and label in RECORD_ANCHOR_LABELS for label in labels)


def is_record_anchor(row):
    """True for the native anchor of a reference, proposal, settings or capability.

    An anchor is a row carrying an exact record type label AND a record comment of
    that label's family in a version this kit reads (v1, and reference-entry-v2) (kittrial-5bb.64 review, coordinator fix (a)). The label
    alone is not evidence - projects use these words as ordinary labels - and nor
    are request:/request-content: labels, which create-child also writes. After this
    kit deploys both halves are guard-protected: the record prefixes are reserved and
    the labels of a real anchor cannot be replaced or removed. Hiding grants no
    authority, so a forged pre-deploy pair only hides that one row.

    The later slices' readers use this same predicate. A writer that crashes after
    creating and labelling an anchor but before posting its first record leaves a row
    that reads as an ordinary closed task until the writer's reconcile posts that
    record; the writer slices own that recovery. `row['comments']` must be the row's
    comments: a caller that read rows without comments fetches them for rows where
    carries_record_label is true.
    """
    if not isinstance(row, dict):
        return False
    if row.get('malformed'):
        import record_json
        return record_json.selected(row, RECORD_ANCHOR_LABELS)
    labels = row.get('labels')
    comments = row.get('comments')
    if not isinstance(labels, (list, tuple)) or not isinstance(comments, list):
        return False
    prefixes = tuple(prefix for label in labels if isinstance(label, str)
                     for prefix in RECORD_ANCHOR_FAMILIES.get(label, ()))
    if not prefixes:
        return False
    for comment in comments:
        text = comment.get('text') if isinstance(comment, dict) else None
        if isinstance(text, str) and any(view.startswith(prefixes)
                                         for view in (text, _reserved_prefix_view(text))):
            return True
    return False


def is_record_comment(text):
    """True for a reference/proposal/settings/capability record comment, any version, and
    (kittrial-5bb.126) for an open-item, item-resolution, owner-answer or
    coordinator-decision record comment, which no kit writes yet.

    The view drops a leading BOM and folds CRLF, as the reserved-prefix guard
    does, so a lookalike is hidden too.
    """
    if not isinstance(text, str):
        return False
    return any(view.startswith(RECORD_COMMENT_FAMILIES)
               for view in (text, _reserved_prefix_view(text)))


def record_comment_kind(text):
    """(kind, version, state) for a record comment, else None.

    `state` is `supported` for a v1 record of one of the designed kinds, and for
    the later versions in SUPPORTED_LATER_VERSIONS (reference-entry-v2, kittrial-5bb.98, and
    reference-entry-v3, kittrial-5bb.104),
    and `unsupported` for anything else (an unknown version or kind), so a later slice's
    reader can report an unknown newer record per entry instead of failing the whole
    read (.41 3.8, .58 3.8). Every version is raw-write reserved either way.
    """
    if not is_record_comment(text):
        return None
    view = _reserved_prefix_view(text)
    match = _RECORD_KIND.match(view)
    if match is None:
        return ('unknown', None, 'unsupported')
    kind, version = match.group(1), int(match.group(2))
    supported = kind in _RECORD_KIND_RESERVATIONS and (version == 1
                                                       or (kind, version) in SUPPORTED_LATER_VERSIONS)
    return (kind, version, 'supported' if supported else 'unsupported')


# The HTTP list asks for the anchors among at most this many labelled rows by id,
# in one `bd show --include-comments`; above it, one `bd export --all` is the cheaper
# read (kittrial-5bb.71 review 01a0f8b5, `scale-and-lock`).
ANCHOR_READ_IDS_MAX = 50


def record_anchor_ids(rows):
    """The sorted ids of the record anchors among full rows (with comments), by the
    same predicate every surface uses. One export answers a whole snapshot, so a
    reader that listed rows without comments pays one read, not one per labelled row
    (kittrial-5bb.71)."""
    return sorted(str(row['id']) for row in rows
                  if isinstance(row, dict) and row.get('id') is not None and is_record_anchor(row))


def hide_records(rows):
    """The rows a surface may show: record anchors dropped, and record comments
    removed from every other row (copied, never mutated in place)."""
    if not isinstance(rows, list):
        return rows
    shown = []
    for row in rows:
        if is_record_anchor(row):
            continue
        comments = row.get('comments') if isinstance(row, dict) else None
        if isinstance(comments, list) and any(
                isinstance(c, dict) and is_record_comment(c.get('text')) for c in comments):
            row = dict(row, comments=[c for c in comments
                                      if not (isinstance(c, dict) and is_record_comment(c.get('text')))])
        shown.append(row)
    return shown


def reserved_label_in_args(args):
    """First reserved-namespace label written by a create/update label flag.

    Raises ``UnreadableList`` for a label value that cannot be read for certain."""
    if not isinstance(args, list):
        return None
    for flag, value in _label_values(args):
        for part in list_flag_values(flag, value):
            label = reserved_label(part.strip())
            if label is not None:
                return label
    return None


def first_reserved_label(labels):
    """First reserved-namespace label in a native label list, or None."""
    if not isinstance(labels, (list, tuple)):
        return None
    for label in labels:
        found = reserved_label(label)
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------------------
# Reserved-label read-before-write guard.
#
# Refusing a reserved label *value* is not enough. Two routes still moved the
# namespace on the contributor path (kittrial-5bb.30):
#   * bd copies parent labels onto a child created with `create --parent X`
#     unless `--no-inherit-labels` is given, so a contributor child of an
#     operator issue holding request:REAL,request-content:<sha> became a second
#     holder ("Duplicate native request records"); `--labels` does not prevent
#     it.
#   * `update X --set-labels ...` replaces the whole set, so a replacement that
#     names no reserved value stripped request:/request-content: from the
#     operator issue and left a planted child as the only holder.
# Both need the affected issue's current labels, so endpoint.execute reads them
# through the native client under the same project lock as the write.
# ---------------------------------------------------------------------------

# Long flags of the two guarded commands that take a value, verified against
# the pinned bd 1.2.2 help output. A value-taking long flag consumes the next
# argv token unless the value is `=joined`, which is what keeps a decoy token
# such as `--title --parent X` from being read as a real flag.
BD_LONG_VALUE_FLAGS = {
    'create': {
        '--acceptance', '--append-notes', '--assignee', '--body-file',
        '--context', '--defer', '--deps', '--description', '--design',
        '--design-file', '--due', '--estimate', '--event-actor',
        '--event-category', '--event-payload', '--event-target',
        '--external-ref', '--file', '--graph', '--id', '--label', '--labels',
        '--metadata', '--mol-type', '--notes', '--parent', '--priority',
        '--repo', '--skills', '--spec-id', '--title', '--type', '--waits-for',
        '--waits-for-gate', '--wisp-type',
    },
    'update': {
        '--acceptance', '--add-label', '--append-notes', '--assignee',
        '--await-id', '--body-file', '--defer', '--description', '--design',
        '--design-file', '--due', '--estimate', '--external-ref', '--metadata',
        '--notes', '--parent', '--priority', '--remove-label', '--session',
        '--set-labels', '--set-metadata', '--spec-id', '--status', '--title',
        '--type', '--unset-metadata',
    },
    # Verbatim from the pinned bd 1.2.2 `close --help`/`reopen --help`, for the
    # status-change guard on record anchors (kittrial-5bb.92 item 4).
    'close': {'--reason', '--reason-file', '--session'},
    'reopen': {'--reason'},
}
BD_LONG_BOOL_FLAGS = {
    'create': {
        '--dry-run', '--ephemeral', '--force', '--no-history',
        '--no-inherit-labels', '--silent', '--stdin', '--validate',
    },
    'update': {
        '--allow-empty-description', '--claim', '--ephemeral', '--history',
        '--no-history', '--persistent', '--stdin',
    },
    'close': {'--claim-next', '--continue', '--force', '--no-auto', '--suggest-next'},
}
# Label-replacing writes: `--set-labels` replaces the whole set and
# `--remove-label` drops named labels, so either can take the reserved
# namespace off a holder. `--add-label`/`--labels` can only add, and adding a
# reserved value is already refused by reserved_label_in_args().
LABEL_REPLACING_FLAGS = ('--set-labels', '--remove-label')


# pflag parses boolean flag values with Go's strconv.ParseBool, which accepts
# exactly these literals and rejects everything else (including `no`, `yes`,
# `2` and the empty value of `--flag=`). The guard must mirror that table
# exactly: a value the guard reads as "false" while bd reads it as invalid or
# true would let a reserved label through, so anything unrecognised fails
# closed rather than defaulting to either answer.
_GO_TRUE_LITERALS = frozenset(('1', 't', 'T', 'TRUE', 'true', 'True'))
_GO_FALSE_LITERALS = frozenset(('0', 'f', 'F', 'FALSE', 'false', 'False'))


def _parse_go_bool(value):
    """Tri-state pflag boolean: True, False, or None when the value is invalid.

    `_bd_scan()` records a bare `--flag` as Python True; an explicit value
    (`--flag=v`, including the empty `--flag=`) arrives as the raw string.
    """
    if value is True:
        return True
    if value is False:
        return False
    if isinstance(value, str):
        if value in _GO_TRUE_LITERALS:
            return True
        if value in _GO_FALSE_LITERALS:
            return False
    return None


NOTE_VALUE_ATTACHMENT_FLAGS = frozenset(('--append-notes', '--notes'))
NOTE_ATTACHMENT_FILE_FLAGS = frozenset(('--file', '-f'))


def _command_value_inventory(args):
    """(command, value_long, short_table) for an argv list."""
    command = args[0] if args and isinstance(args[0], str) else None
    if command in ('create', 'update', 'close', 'reopen'):
        return command, BD_LONG_VALUE_FLAGS.get(command, set()) | BD_GLOBAL_VALUE_FLAGS, _short_flag_table(command)
    if command == 'comments':
        _, subcommand = _bd_command_context(args)
        return command, BD_COMMENT_ADD_VALUE_FLAGS | BD_GLOBAL_VALUE_FLAGS, _short_flag_table('comments', subcommand)
    if command == 'dep':
        subcommand = _dep_subcommand(args)
        return command, BD_DEP_VALUE_LONG_FLAGS | BD_GLOBAL_VALUE_FLAGS, _short_flag_table('dep', subcommand)
    return command, READ_VALUE_FLAGS.get(command, frozenset()) | BD_GLOBAL_VALUE_FLAGS, _short_flag_table(command)


def _value_flag_taking_next(token, value_long, table):
    """The flag spelling when ``token`` consumes the next argv token as its value, else None."""
    if not isinstance(token, str) or len(token) <= 1 or not token.startswith('-'):
        return None
    if token.startswith('--'):
        name, sep, _ = token.partition('=')
        return name if not sep and name in value_long else None
    body = token[1:]
    end = body.find('=')
    chars = body[:end] if end != -1 else body
    attached = body[end + 1:] if end != -1 else None
    for position, ch in enumerate(chars):
        spec = table.get(ch) if table else None
        if spec is None:
            return None
        if spec == 'value':
            return '-' + ch if attached is None and position == len(chars) - 1 else None
    return None


def attachment_value_refusal(args, attachments=None):
    """Sentence refusing a value-taking flag directly followed by a file attachment, or None.

    Only ``--append-notes`` and ``--notes`` on ``create``/``update`` take a ``--file``/``-f``
    attachment as their inline text value (kittrial-5bb.517). Any other value flag followed by
    an ``@attachment:`` token is refused before bd runs so a literal ``--file`` is never passed
    as the flag's value and the file text is never read as a positional task id.
    """
    if not isinstance(args, list) or not args or not isinstance(args[0], str):
        return None
    command, value_long, table = _command_value_inventory(args)
    index = 1
    while index < len(args):
        token = args[index]
        if not isinstance(token, str):
            index += 1
            continue
        if token == '--':
            break
        flag_name = _value_flag_taking_next(token, value_long, table)
        if flag_name is not None:
            if index + 1 < len(args):
                next_token = args[index + 1]
                if isinstance(next_token, str) and next_token.startswith('@attachment:'):
                    item = ((attachments or {}).get(next_token.partition(':')[2])
                            if isinstance(attachments, dict) else None)
                    att_flag = (item.get('flag')
                                if isinstance(item, dict) and isinstance(item.get('flag'), str)
                                else '--file')
                    if not (command in ('create', 'update')
                            and flag_name in NOTE_VALUE_ATTACHMENT_FLAGS
                            and isinstance(item, dict)
                            and att_flag in NOTE_ATTACHMENT_FILE_FLAGS
                            and isinstance(item.get('text'), str)):
                        return ('%s does not take %s as its value; only --append-notes and --notes '
                                'take a file attachment (--file or -f)'
                                % (shown_token(flag_name), shown_token(att_flag)))
                    if '\0' in item['text']:
                        return 'the text attached for %s holds a NUL character, which no command can carry' % shown_token(flag_name)
            index += 2
            continue
        index += 1
    return None


def expand_bd_attachments(args, attachments=None, paths=None):
    """Expand ``@attachment:`` tokens in ``args`` with one shared rule across every guard and bd.

    On ``create``/``update``, ``--append-notes`` or ``--notes`` directly followed by a ``--file``
    or ``-f`` attachment expands that attachment in place to the single inline note text token.
    Any other value-taking flag directly followed by an ``@attachment:`` token receives ``None``
    as its value (never a literal ``--file`` flag or a leaked positional operand). Every other
    ``@attachment:`` token expands to ``[flag, paths[key] if paths is given else text]``.
    """
    if not isinstance(args, list) or not args:
        return []
    if attachments is None:
        return list(args)
    command, value_long, table = _command_value_inventory(args)
    expanded = [args[0]]
    index = 1
    end_of_flags = False
    while index < len(args):
        token = args[index]
        if not isinstance(token, str):
            expanded.append(token)
            index += 1
            continue
        if token == '--':
            end_of_flags = True
            expanded.append(token)
            index += 1
            continue
        if not end_of_flags:
            flag_name = _value_flag_taking_next(token, value_long, table)
            if flag_name is not None:
                if index + 1 >= len(args):
                    expanded.append(token)
                    index += 1
                    continue
                next_token = args[index + 1]
                if isinstance(next_token, str) and next_token.startswith('@attachment:'):
                    key = next_token.partition(':')[2]
                    item = attachments.get(key) if isinstance(attachments, dict) else None
                    if (command in ('create', 'update')
                            and flag_name in NOTE_VALUE_ATTACHMENT_FLAGS
                            and isinstance(item, dict)
                            and item.get('flag') in NOTE_ATTACHMENT_FILE_FLAGS
                            and isinstance(item.get('text'), str)):
                        expanded.extend([token, item['text']])
                    else:
                        expanded.extend([token, None])
                    index += 2
                    continue
                expanded.extend([token, next_token])
                index += 2
                continue
        if token.startswith('@attachment:'):
            key = token.partition(':')[2]
            item = attachments.get(key) if isinstance(attachments, dict) else None
            if (not isinstance(item, dict)
                    or not isinstance(item.get('flag'), str)
                    or not isinstance(item.get('text'), str)):
                expanded.append(None)
            else:
                value = str(paths[key]) if (paths is not None and key in paths) else item['text']
                expanded.extend([item['flag'], value])
            index += 1
            continue
        expanded.append(token)
        index += 1
    return expanded


def _bd_scan(args, command, *, value_slots=None):
    """Structurally scan a create/update argv list.

    Returns (flags, operands, unknown): `flags` is an ordered list of
    (name, value) with the command's verified long and short inventories, so
    values are consumed and never mistaken for operands or flags; `operands`
    are the positional tokens; `unknown` holds tokens whose flag shape could
    not be resolved, which makes the scan ambiguous and fails closed.
    """
    value_long = BD_LONG_VALUE_FLAGS.get(command, set()) | BD_GLOBAL_VALUE_FLAGS
    bool_long = BD_LONG_BOOL_FLAGS.get(command, set()) | BD_GLOBAL_BOOL_FLAGS
    table = _short_flag_table(command)
    flags = []
    operands = []
    unknown = []
    index = 1
    end_of_flags = False
    while index < len(args):
        token = args[index]
        if not isinstance(token, str):
            unknown.append(token)
            index += 1
            continue
        if end_of_flags:
            operands.append(token)
            index += 1
            continue
        if token == '--':
            end_of_flags = True
            index += 1
            continue
        if len(token) > 1 and token.startswith('--'):
            name, sep, value = token.partition('=')
            if name in value_long:
                prefix = len(name) + 1 if sep else 0
                if not sep:
                    has_next = index + 1 < len(args)
                    value = (args[index + 1]
                             if has_next and isinstance(args[index + 1], str) else None)
                    if has_next and value is None:
                        unknown.append(name)
                    index += 1
                flags.append((name, value))
                if value_slots is not None and value is not None:
                    value_slots.append((name, index, prefix))
            elif name in bool_long:
                flags.append((name, value if sep else True))
            else:
                unknown.append(token)
            index += 1
            continue
        if len(token) > 1 and token.startswith('-'):
            body = token[1:]
            end = body.find('=')
            chars = body[:end] if end != -1 else body
            if not chars:
                unknown.append(token)   # `-=x` names no flag
            position = 0
            while position < len(chars):
                ch = chars[position]
                spec = table.get(ch) if table else None
                if spec is None or body.startswith('test.', position):
                    unknown.append(token)   # bd drops what begins with `-test.`: it is no --type
                    break
                if spec == 'value':
                    if position < len(body) - 1:
                        value = _joined_value(body[position + 1:])
                        prefix = len(token) - len(value)
                    else:
                        has_next = index + 1 < len(args)
                        value = (args[index + 1]
                                 if has_next and isinstance(args[index + 1], str) else None)
                        if has_next and value is None:
                            unknown.append('-' + ch)
                        index += 1
                        prefix = 0
                    flags.append(('-' + ch, value))
                    if value_slots is not None and value is not None:
                        value_slots.append(('-' + ch, index, prefix))
                    break
                flags.append(('-' + ch, True))
                position += 1
            index += 1
            continue
        operands.append(token)
        index += 1
    return flags, operands, unknown


def bd_flag_values(args, attachments=None):
    """(name, value) for every flag of a `create`/`update` argv, as pflag parses it.

    The ONE shorthand-aware reader the claiming guards share (kittrial-5bb.352 review
    items B1/B2). The stock endpoint scans only matched a token that started with the
    short letter, so pflag's boolean-cluster form (`-qa W`, `-qaW`, `-qsin_progress`)
    hid the assignee and status flags from them. This delegates to `_bd_scan`, whose
    inventory is the pinned bd 1.2.2 one: a single-dash token is a run of shorthand
    letters, a value-taking letter consumes the rest of the token (`-aW`, `-sin_progress`)
    or the next argv token (`-a W`, `-qs in_progress`), `=value` is accepted
    (`-a=W`, `-s=in_progress`), and `--` ends flag parsing. A shorthand is reported as
    ``-<letter>``; long flags keep their ``--name`` spelling. Unknown flags are not
    guessed at: the caller of this function (the raw create/update path) has already
    refused them with `unresolved_bd_flags` before any guard runs.
    """
    if not isinstance(args, list) or not args:
        return []
    command = args[0] if isinstance(args[0], str) else None
    if command not in ('create', 'update'):
        return []
    expanded = expand_bd_attachments(args, attachments) if attachments is not None else args
    flags, _, _ = _bd_scan(expanded, command)
    return flags


def bd_flag_value_slots(args):
    """Return (flag, argv index, value offset) for parsed create/update values."""
    slots = []
    if args and args[0] in ('create', 'update'):
        _bd_scan(args, args[0], value_slots=slots)
    return slots


def unresolved_bd_flags(args, attachments=None):
    """Unresolvable create/update flags; a non-empty list must fail the guard.

    The raw create/update path resolves its flag surface from the pinned bd
    1.2.2 inventory, which includes the undocumented `create --label` alias of
    `--labels`. A token outside that inventory could be another hidden or
    deprecated label-writing alias (or a value-taking flag whose value the scan
    would misread as a flag), so it is refused rather than assumed harmless.
    bd itself rejects a genuinely unknown flag, so this only tightens the guard.
    """
    if not isinstance(args, list) or not args:
        return []
    command = args[0] if isinstance(args[0], str) else None
    if command not in ('create', 'update'):
        return []
    expanded = expand_bd_attachments(args, attachments) if attachments is not None else args
    _, _, unknown = _bd_scan(expanded, command)
    return list(unknown)


def label_guard_request(args, attachments=None):
    """Describe the read-before-write reserved-label check an argv list needs.

    Returns None when the invocation cannot move a reserved label, else a dict:

      {'kind': 'inherit', 'target': parent_id|None, 'ambiguous': bool}
          `create --parent X` without an effective --no-inherit-labels: X's
          labels must be read before the child inherits them.
      {'kind': 'replace', 'targets': [id, ...], 'ambiguous': bool}
          `update ... --set-labels/--remove-label`: every named target's labels
          must be read before the replacement.

    Anything the scan cannot resolve (unknown flag, repeated --parent, missing
    parent value, an unparseable --no-inherit-labels value, no target operand)
    is reported as ambiguous so the caller fails closed rather than guessing.
    An unknown flag is NEVER discarded before the branch decision: it could be
    an undocumented label alias (bd 1.2.2 accepts `create --label`) or a
    replacement switch, so it keeps the request ambiguous in both branches.
    """
    if not isinstance(args, list) or not args:
        return None
    command = args[0] if isinstance(args[0], str) else None
    if command not in ('create', 'update'):
        return None
    expanded = expand_bd_attachments(args, attachments) if attachments is not None else args
    flags, operands, unknown = _bd_scan(expanded, command)
    ambiguous = bool(unknown)
    if command == 'create':
        parents = [value for name, value in flags if name == '--parent']
        # pflag parses every occurrence with strconv.ParseBool and the LAST one
        # wins, so a repeated flag is decided by its final value: an explicit
        # truthy value disables the inheritance guard, while `=f`/`=F`/`=0`/...
        # mean inheritance, exactly as strconv.ParseBool reads them. Any
        # occurrence bd cannot parse makes bd reject the whole command with an
        # error, so the guard refuses too instead of guessing which spelling bd
        # would have used.
        no_inherit = False
        invalid_bool = False
        for name, value in flags:
            if name != '--no-inherit-labels':
                continue
            parsed = _parse_go_bool(value)
            if parsed is None:
                invalid_bool = True
            else:
                no_inherit = parsed
        if invalid_bool or ambiguous:
            return {'kind': 'inherit',
                    'target': parents[0] if parents else None,
                    'ambiguous': True}
        if no_inherit or not parents:
            return None
        if len(parents) > 1 or not parents[0]:
            return {'kind': 'inherit', 'target': parents[0], 'ambiguous': True}
        return {'kind': 'inherit', 'target': parents[0], 'ambiguous': False}
    replacing = [name for name, _ in flags if name in LABEL_REPLACING_FLAGS]
    if not replacing and not ambiguous:
        return None
    # `@attachment:` tokens are transport placeholders, not issue IDs; the
    # endpoint expands them into file flags after this guard.
    targets = [token for token in operands
               if not token.startswith('@attachment:')]
    if not targets:
        # bd would fall back to the last touched issue, which the guard cannot
        # resolve: fail closed.
        ambiguous = True
    return {'kind': 'replace', 'targets': targets, 'ambiguous': ambiguous}


# Backwards-compatible aliases for the previous flag tables.
COMMENT_NO_VALUE_FLAGS = BD_GLOBAL_BOOL_FLAGS
COMMENT_FLAGS_WITH_VALUE = {'-f', '--file'}


# The `update` flags that move an anchor's status or assignee. `--status`/`-s` set the
# status field in any spelling; `--claim` moves it to in_progress and assigns the acting
# actor; `--defer` moves it to deferred; `--assignee`/`-a` changes the assignee. A record
# anchor is created closed on purpose and hidden from work, so every one of these is
# refused on one (kittrial-5bb.92 review item 1). The value-taking spellings are the
# pinned bd 1.2.2 inventory already used by `_bd_scan`, so `-sopen`, `-s=open` and
# `-s open` all resolve to the same flag and `-a` cannot be mistaken for a label flag.
STATUS_ASSIGNEE_LONG_FLAGS = ('--status', '--defer', '--assignee')
STATUS_ASSIGNEE_SHORT_FLAGS = ('-s', '-a')


def _moves_status_or_assignee(flags):
    """Whether an `update` flag list changes an anchor's status or assignee.

    pflag decides a repeated boolean by its LAST occurrence, so `--claim` follows the
    same rule as `--no-inherit-labels`: an explicit false last means bd does not claim.
    An unparseable value makes bd reject the whole command, so the guard treats it as a
    change and fails closed instead of guessing which spelling bd would have used. The
    value-taking flags are unconditional: any occurrence moves the field.
    """
    move = False
    claim = False
    for name, value in flags:
        if name in STATUS_ASSIGNEE_LONG_FLAGS or name in STATUS_ASSIGNEE_SHORT_FLAGS:
            move = True
        elif name == '--claim':
            parsed = _parse_go_bool(value)
            if parsed is None:
                move = True
            else:
                claim = parsed
    return move or claim


def status_change_targets(args, attachments=None):
    """The ids a status/assignee-moving invocation names, for the guard.

    Covers `close`, `reopen`, and `update` with any flag that changes status or
    assignee (`--status`/`-s` in every spelling, `--claim`, `--defer`,
    `--assignee`/`-a`), so the record-anchor guard cannot be bypassed by the short
    flag or by the claim/defer/assign shortcuts (kittrial-5bb.92 review item 1).

    Returns ``None`` when the invocation cannot move a status or assignee, else
    ``(command, targets)``. ``targets`` is the positional issue ids, or ``None`` when
    the scan is ambiguous (an unknown flag) or names no issue: bd would then act on the
    last touched issue, which the record-anchor guard cannot verify, so the caller
    fails closed. Verbatim pinned bd 1.2.2 close/reopen flag inventories are used, so a
    flag value is never mistaken for an issue id (kittrial-5bb.92 item 4).
    """
    if not isinstance(args, list) or not args:
        return None
    command = args[0] if isinstance(args[0], str) else None
    if command not in ('close', 'reopen', 'update'):
        return None
    expanded = expand_bd_attachments(args, attachments) if attachments is not None else args
    flags, operands, unknown = _bd_scan(expanded, command)
    if command == 'update' and not _moves_status_or_assignee(flags):
        return None
    if unknown:
        return (command, None)
    targets = [token for token in operands if not token.startswith('@attachment:')]
    return (command, targets or None)


def title_change_targets(args, attachments=None):
    """The ids an `update` that changes a title names, for the record-anchor guard (kittrial-5bb.97).

    ``None`` when the invocation is not an `update` with `--title` (bd 1.2.2 has no short
    flag for it). Otherwise the positional ids; or the string ``'unnamed'`` when the scan
    is ambiguous (an unknown flag) or names no row: bd would then act on the row it touched
    last, which the guard cannot check, so the caller fails closed.
    """
    if not isinstance(args, list) or not args or args[0] != 'update':
        return None
    expanded = expand_bd_attachments(args, attachments) if attachments is not None else args
    flags, operands, unknown = _bd_scan(expanded, 'update')
    if not any(name == '--title' for name, _ in flags):
        return None
    targets = [token for token in operands if not token.startswith('@attachment:')]
    return 'unnamed' if unknown or not targets else targets


# ---------------------------------------------------------------------------
# The rows a contributor write names (kittrial-5bb.113, reviews 01a109cc and 01a10c0b).
#
# A bd write reaches rows in more ways than an id on the command line: with no id it
# acts on the row bd touched last; `close --claim-next` claims a row bd chooses;
# `create --id` replaces the row that has that id; `dep add --file` takes ids from a
# file; and bd resolves an id from any substring of the part after the project
# prefix (`slot`, `e-s` and the single character `-` all reach `P-merge-slot`).
# Guessing which token could reach which row failed twice, so nothing is guessed:
# `write_targets` says, for every command a contributor may run, exactly which
# tokens name rows, and refuses the forms whose rows are not named at all. The
# endpoint then resolves every named token through bd before the write.
#
#   command            rows it writes                                   how they are named
#   create             a new row; the row with the same id if --id      --id (must not exist); --parent,
#                      names one that exists (bd replaces it)           --deps, --waits-for
#   create -f/--file,  rows described in a file                         not named: refused
#     --graph
#   update             each positional id; --parent                     positional ids; none: refused
#                                                                       (bd would use the last touched row)
#   close              each positional id                               positional ids; none: refused
#   close --claim-next the next ready row, chosen by bd                 not named: refused
#   close --continue   the next step of a molecule, chosen by bd        not named: refused
#   reopen             each positional id                               positional ids; none: refused
#   comments add       the first positional                             that operand; none: refused
#   dep add/remove/    both ends                                        positional ids, --blocked-by,
#     relate/unrelate                                                   --depends-on
#   dep ID --blocks    both ends                                        the positional id and -b/--blocks
#   dep add --file     the ends of every edge in the file               from/to/issue_id/depends_on_id of
#                                                                       each line; unreadable: refused
#   list, show, ready, search, count, state, lint, comments ID,
#   dep list/tree/cycles                                                reads: READ_FLAGS decides; a read flag
#                                                                       that claims a row is refused
#
# `external:PROJECT:CAPABILITY` in a dependency is not a row and is not resolved.
# ---------------------------------------------------------------------------
#: Every flag of every WRITING bd 1.2.2 command a contributor may run, and how it bears on rows:
#:   'row'     its value names existing rows; they are resolved before the write
#:   'new'     the explicit id of a new row; it must not exist
#:   'chosen'  bd chooses the row it writes: refused
#:   'file'    rows come from a file: refused, except `dep add --file`, whose edges are read
#:   'label'   a label write; the reserved-label guard decides
#:   'plain'   names no row
#: Taken from `bd COMMAND --help` of the pinned binary plus the hidden `create --label`.
#: tests/test_bd_write_flags.py compares it with the help of a real bd when one is
#: available, so a new bd version's flags are noticed before they are trusted.
WRITE_FLAGS = {
    'create': {
        '--acceptance': 'plain', '--append-notes': 'plain', '--assignee': 'plain', '--body-file': 'plain',
        '--context': 'plain', '--defer': 'plain', '--deps': 'row', '--description': 'plain', '--design': 'plain',
        '--design-file': 'plain', '--dry-run': 'plain', '--due': 'plain', '--ephemeral': 'plain', '--estimate': 'plain',
        '--event-actor': 'plain', '--event-category': 'plain', '--event-payload': 'plain', '--event-target': 'plain',
        '--external-ref': 'plain', '--file': 'file', '--force': 'plain', '--graph': 'file', '--id': 'new',
        '--label': 'label', '--labels': 'label', '--metadata': 'plain', '--mol-type': 'plain', '--no-history': 'plain',
        '--no-inherit-labels': 'plain', '--notes': 'plain', '--parent': 'row', '--priority': 'plain', '--repo': 'plain',
        '--silent': 'plain', '--skills': 'plain', '--spec-id': 'plain', '--stdin': 'plain', '--title': 'plain',
        '--type': 'plain', '--validate': 'plain', '--waits-for': 'row', '--waits-for-gate': 'plain', '--wisp-type': 'plain'},
    'update': {
        '--acceptance': 'plain', '--add-label': 'label', '--allow-empty-description': 'plain', '--append-notes': 'plain',
        '--assignee': 'plain', '--await-id': 'plain', '--body-file': 'plain', '--claim': 'plain', '--defer': 'plain',
        '--description': 'plain', '--design': 'plain', '--design-file': 'plain', '--due': 'plain', '--ephemeral': 'plain',
        '--estimate': 'plain', '--external-ref': 'plain', '--history': 'plain', '--metadata': 'plain',
        '--no-history': 'plain', '--notes': 'plain', '--parent': 'row', '--persistent': 'plain', '--priority': 'plain',
        '--remove-label': 'label', '--session': 'plain', '--set-labels': 'label', '--set-metadata': 'plain',
        '--spec-id': 'plain', '--status': 'plain', '--stdin': 'plain', '--title': 'plain', '--type': 'plain',
        '--unset-metadata': 'plain'},
    'close': {'--claim-next': 'chosen', '--continue': 'chosen', '--force': 'plain', '--no-auto': 'plain',
              '--reason': 'plain', '--reason-file': 'plain', '--session': 'plain', '--suggest-next': 'plain'},
    'reopen': {'--reason': 'plain'},
    'comments add': {'--author': 'plain', '--file': 'plain'},
    'dep': {'--blocks': 'row', '--no-cycle-check': 'plain'},
    'dep add': {'--blocked-by': 'row', '--depends-on': 'row', '--file': 'file', '--no-cycle-check': 'plain',
                '--type': 'plain'},
    'dep remove': {}, 'dep relate': {}, 'dep unrelate': {},
}
#: Every flag of every READING bd 1.2.2 command a contributor may run, and how it bears on rows:
#:   'plain'   the invocation only reads
#:   'write'   the flag makes bd move a row it chooses: refused before any native write
#:   'hold'    the flag makes bd wait and hold the whole project: refused before any native write
#: The reviewer of kittrial-5bb.113 revision 3 ran `bd ready --claim` as a contributor and
#: bd answered "Claimed issue: PROJECT-merge-slot": `ready` was on the read side of the table
#: above, so nothing looked at its flags, and bd claimed the priority-0 slot by itself. Every
#: read is now here, and every flag of every read is named, so a flag that makes a read write
#: is either refused (this table) or noticed when the pinned bd changes (the help comparison
#: in tests/test_bd_write_flags.py, which covers reads as well as writes).
#: kittrial-5bb.138 added `list --watch` and `show ID --watch`: they never return until the
#: endpoint's 120 second timeout and hold the whole project meanwhile (a measured 117 second
#: wait for another actor on the same project), so they are classed 'hold' and refused like
#: `ready --claim`. bd prints the short `-w`, which reaches the same pump and is refused
#: through READ_SHORT_FLAGS.
#: `comments TASK` uses the `comments` inventory (bd's shorthand for `comments list`).
READ_FLAGS = {
    'list': {
        '--all': 'plain', '--assignee': 'plain', '--closed-after': 'plain', '--closed-before': 'plain',
        '--created-after': 'plain', '--created-before': 'plain', '--defer-after': 'plain', '--defer-before': 'plain',
        '--deferred': 'plain', '--desc-contains': 'plain', '--due-after': 'plain', '--due-before': 'plain',
        '--empty-description': 'plain', '--exclude-label': 'plain', '--exclude-type': 'plain', '--flat': 'plain',
        '--format': 'plain', '--has-metadata-key': 'plain', '--id': 'plain', '--include-gates': 'plain',
        '--include-infra': 'plain', '--include-templates': 'plain', '--label': 'plain', '--label-any': 'plain',
        '--label-pattern': 'plain', '--label-regex': 'plain', '--limit': 'plain', '--long': 'plain',
        '--metadata-field': 'plain', '--mol-type': 'plain', '--no-assignee': 'plain', '--no-labels': 'plain',
        '--no-pager': 'plain', '--no-parent': 'plain', '--no-pinned': 'plain', '--notes-contains': 'plain',
        '--offset': 'plain', '--overdue': 'plain', '--parent': 'plain', '--pinned': 'plain', '--pretty': 'plain',
        '--priority': 'plain', '--priority-max': 'plain', '--priority-min': 'plain', '--ready': 'plain',
        '--reverse': 'plain', '--skip-labels': 'plain', '--sort': 'plain', '--spec': 'plain', '--status': 'plain',
        '--title': 'plain', '--title-contains': 'plain', '--tree': 'plain', '--type': 'plain',
        '--updated-after': 'plain', '--updated-before': 'plain', '--watch': 'hold', '--wisp-type': 'plain',
    },
    'show': {
        '--as-of': 'plain', '--children': 'plain', '--current': 'plain', '--id': 'plain',
        '--include-comments': 'plain', '--include-dependents': 'plain', '--local-time': 'plain', '--long': 'plain',
        '--refs': 'plain', '--short': 'plain', '--thread': 'plain', '--watch': 'hold',
    },
    'ready': {
        '--assignee': 'plain', '--claim': 'write', '--exclude-label': 'plain', '--exclude-type': 'plain',
        '--explain': 'plain', '--gated': 'plain', '--has-metadata-key': 'plain', '--include-deferred': 'plain',
        '--include-ephemeral': 'plain', '--label': 'plain', '--label-any': 'plain', '--limit': 'plain',
        '--metadata-field': 'plain', '--mol': 'plain', '--mol-type': 'plain', '--offset': 'plain',
        '--parent': 'plain', '--plain': 'plain', '--pretty': 'plain', '--priority': 'plain', '--sort': 'plain',
        '--type': 'plain', '--unassigned': 'plain',
    },
    'search': {
        '--assignee': 'plain', '--closed-after': 'plain', '--closed-before': 'plain', '--created-after': 'plain',
        '--created-before': 'plain', '--desc-contains': 'plain', '--empty-description': 'plain',
        '--external-contains': 'plain', '--has-metadata-key': 'plain', '--label': 'plain', '--label-any': 'plain',
        '--limit': 'plain', '--long': 'plain', '--metadata-field': 'plain', '--no-assignee': 'plain',
        '--no-labels': 'plain', '--notes-contains': 'plain', '--priority-max': 'plain', '--priority-min': 'plain',
        '--query': 'plain', '--reverse': 'plain', '--sort': 'plain', '--status': 'plain', '--type': 'plain',
        '--updated-after': 'plain', '--updated-before': 'plain',
    },
    'count': {
        '--assignee': 'plain', '--by-assignee': 'plain', '--by-label': 'plain', '--by-priority': 'plain',
        '--by-status': 'plain', '--by-type': 'plain', '--closed-after': 'plain', '--closed-before': 'plain',
        '--created-after': 'plain', '--created-before': 'plain', '--desc-contains': 'plain',
        '--empty-description': 'plain', '--id': 'plain', '--include-infra': 'plain', '--label': 'plain',
        '--label-any': 'plain', '--no-assignee': 'plain', '--no-labels': 'plain', '--notes-contains': 'plain',
        '--priority': 'plain', '--priority-max': 'plain', '--priority-min': 'plain', '--status': 'plain',
        '--title': 'plain', '--title-contains': 'plain', '--type': 'plain', '--updated-after': 'plain',
        '--updated-before': 'plain',
    },
    'state': {},
    'lint': {
        '--status': 'plain', '--type': 'plain',
    },
    'comments': {
        '--local-time': 'plain',
    },
    'comments list': {},
    'dep': {
        '--blocks': 'plain', '--no-cycle-check': 'plain',
    },
    'dep list': {
        '--direction': 'plain', '--type': 'plain',
    },
    'dep tree': {
        '--direction': 'plain', '--format': 'plain', '--max-depth': 'plain', '--reverse': 'plain',
        '--show-all-paths': 'plain', '--status': 'plain',
    },
    'dep cycles': {},
}
#: The read flags that take a value, so the read scan consumes the value instead of reading
#: it as a flag (`bd ready -a --claim` names the actor `--claim`; it does not claim).
#: From `bd COMMAND --help` of the pinned bd, which prints a type after a value flag.
READ_VALUE_FLAGS = {
    'list': frozenset(['--assignee', '--closed-after', '--closed-before', '--created-after', '--created-before',
                       '--defer-after', '--defer-before', '--desc-contains', '--due-after', '--due-before',
                       '--exclude-label', '--exclude-type', '--format', '--has-metadata-key', '--id', '--label',
                       '--label-any', '--label-pattern', '--label-regex', '--limit', '--metadata-field', '--mol-type',
                       '--notes-contains', '--offset', '--parent', '--priority', '--priority-max', '--priority-min',
                       '--sort', '--spec', '--status', '--title', '--title-contains', '--type', '--updated-after',
                       '--updated-before', '--wisp-type']),
    'show': frozenset(['--as-of', '--id']),
    'ready': frozenset(['--assignee', '--exclude-label', '--exclude-type', '--has-metadata-key', '--label',
                        '--label-any', '--limit', '--metadata-field', '--mol', '--mol-type', '--offset', '--parent',
                        '--priority', '--sort', '--type']),
    'search': frozenset(['--assignee', '--closed-after', '--closed-before', '--created-after', '--created-before',
                         '--desc-contains', '--external-contains', '--has-metadata-key', '--label', '--label-any',
                         '--limit', '--metadata-field', '--notes-contains', '--priority-max', '--priority-min',
                         '--query', '--sort', '--status', '--type', '--updated-after', '--updated-before']),
    'count': frozenset(['--assignee', '--closed-after', '--closed-before', '--created-after', '--created-before',
                        '--desc-contains', '--id', '--label', '--label-any', '--notes-contains', '--priority',
                        '--priority-max', '--priority-min', '--status', '--title', '--title-contains', '--type',
                        '--updated-after', '--updated-before']),
    'state': frozenset(),
    'lint': frozenset(['--status', '--type']),
    'comments': frozenset(),
    'comments list': frozenset(),
    'dep': frozenset(['--blocks']),
    'dep list': frozenset(['--direction', '--type']),
    'dep tree': frozenset(['--direction', '--format', '--max-depth', '--status']),
    'dep cycles': frozenset(),
}
#: The short spellings of READ_FLAGS entries whose class is not 'plain'. bd 1.2.2 prints
#: `-w, --watch` for `list` and `show`; the short spelling reaches the same pump, so it is
#: refused with the long one (kittrial-5bb.138). The guarded spelling may sit anywhere in a
#: short cluster before the first value-taking letter (`-qw`, `-vw`), which `_read_writes`
#: scans letter by letter. A short flag's value is not resolved, so this can only refuse
#: more, never less.
READ_SHORT_FLAGS = {
    'list': {'-w': '--watch'},
    'show': {'-w': '--watch'},
}
MERGE_SLOT_SUFFIX = '-merge-slot'
#: A project name holds no hyphen (admin.validate_name), so the slot's id has this exact shape.
MERGE_SLOT_ID = re.compile(r'[a-z][a-z0-9]{1,23}-merge-slot')
#: Flags whose value is, or holds, an issue id on create/update.
_ID_VALUE_FLAGS = ('--parent', '--deps', '--waits-for')
_DEP_READS = ('list', 'tree', 'cycles')
_DEP_VALUE_FLAGS = {'--blocks': True, '--blocked-by': True, '--depends-on': True, '--type': False, '--file': None}
_DEP_BOOL_FLAGS = {'--no-cycle-check', '--help'}
_EDGE_FIELDS = ('from', 'to', 'issue_id', 'depends_on_id')
EDGE_LINES_MAX = 1000


def is_merge_slot_id(value):
    """Whether ``value`` is the id bd gives a project's merge slot: exactly ``PROJECT-merge-slot``."""
    return isinstance(value, str) and MERGE_SLOT_ID.fullmatch(value) is not None


def _list_flag_ids(flag, value):
    """The ids in a value of a flag bd reads as a list, or raise ``UnreadableList``."""
    entries = list_flag_values(flag, value)
    if not entries:
        return []
    if '"' in value and any('"' in entry or ',' in entry for entry in entries):
        raise UnreadableList(flag, value)        # no id holds either, so what bd would make of it is not known
    return _id_pieces(value, entries) if value.strip() else []


def _id_pieces(value, entries=None):
    """The ids in the value of a flag or operand that names rows, each perhaps ``type:id``.

    ``entries`` are those of ``--deps``, the one list among them, already read. The others are plain strings to bd;
    their value is split at each comma all the same, quotes kept, so that every piece must name a row, and a quoted
    id names none and the write is refused."""
    pieces = []
    for part in str(value).split(',') if entries is None else entries:
        part = part.strip()
        if part.startswith('external:'):
            continue
        # As bd reads `type:id`: the id is all that follows the first colon. One that holds a colon names no row.
        kind, colon, rest = part.partition(':')
        pieces.append(rest.strip() if colon else kind)
    return pieces


def _true_flag(flags, name):
    """Whether a boolean flag is on: pflag takes the last occurrence; an unparseable value counts."""
    on = False
    for flag, value in flags:
        if flag == name:
            parsed = _parse_go_bool(value)
            on = True if parsed is None else parsed
    return on


def _edge_ids(text):
    """The ids named by a ``dep add --file`` JSONL body, or raise ValueError."""
    import record_json
    lines = [line for line in str(text).split('\n') if line.strip()]
    if len(lines) > EDGE_LINES_MAX:
        raise ValueError('more than %d edges' % EDGE_LINES_MAX)
    found = []
    for number, line in enumerate(lines, 1):
        edge = record_json.loads(line)
        if not isinstance(edge, dict):
            raise ValueError('line %d is not an object' % number)
        ends = [edge[field] for field in _EDGE_FIELDS if field in edge]
        if len(ends) < 2 or any(not isinstance(end, str) or not end.strip() for end in ends):
            raise ValueError('line %d does not name both ends as text' % number)
        found += [piece for end in ends for piece in _id_pieces(end)]
    return found


def _dep_targets(args, attachments):
    """(targets, refusal) of a writing ``bd dep`` invocation."""
    targets, index, tokens = [], 1, args
    subcommand_seen = False
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not isinstance(token, str):
            return [], 'an argument is not text'
        if token.startswith('@attachment:'):
            item = (attachments or {}).get(token.partition(':')[2])
            if not isinstance(item, dict) or item.get('flag') != '--file' or not isinstance(item.get('text'), str):
                return [], 'a file given to `dep` must be the --file list of edges'
            try:
                targets += _edge_ids(item['text'])
            except ValueError as error:
                return [], 'the --file list of edges could not be read (%s), so its tasks are not named' % error
            continue
        if token == '--':
            targets += [piece for rest in tokens[index:] if isinstance(rest, str) for piece in _id_pieces(rest)]
            break
        if len(token) > 1 and token.startswith('--'):
            name, joined, value = token.partition('=')
            if name in _DEP_VALUE_FLAGS:
                if not joined:
                    value = tokens[index] if index < len(tokens) and isinstance(tokens[index], str) else ''
                    index += 1
                if _DEP_VALUE_FLAGS[name] is None:
                    return [], 'a raw --file path is not accepted; send the list of edges as an attachment'
                if _DEP_VALUE_FLAGS[name]:
                    targets += _id_pieces(value)
            elif name in _DEP_BOOL_FLAGS or name in BD_GLOBAL_BOOL_FLAGS:
                pass
            elif name in BD_GLOBAL_VALUE_FLAGS:
                index += 0 if joined else 1
            else:
                return [], 'the flag %s is not one this interface can resolve to tasks' % shown_token(name)
            continue
        if len(token) > 1 and token.startswith('-'):
            # `-b ID`, `-bID`, `-b=ID` (the parent form's --blocks) and `-t TYPE`; nothing else names a row.
            letter, rest = token[1], _joined_value(token[2:])
            if letter == 'b':
                if not rest:
                    rest = tokens[index] if index < len(tokens) and isinstance(tokens[index], str) else ''
                    index += 1
                targets += _id_pieces(rest)
            elif letter == 't':
                index += 0 if rest else 1
            elif token not in ('-h', '-q', '-v'):
                return [], 'the flag %s is not one this interface can resolve to tasks' % shown_token(token)
            continue
        if not subcommand_seen and token in BD_DEP_SUBCOMMAND_ALIASES:
            subcommand_seen = True
            continue
        subcommand_seen = True
        targets += _id_pieces(token)
    return targets, None


def shown_token(token):
    """A caller-written token for a refusal: bounded, and quoted when it is not a plain word."""
    text = str(token)[:60]
    return text if re.fullmatch(r'[A-Za-z0-9_.:=-]+', text) else json.dumps(text, ensure_ascii=True)


def read_invocation_label(args):
    """The READ_FLAGS key of a READ invocation, or None when this is not one of those reads.

    ``comments TASK`` (bd's shorthand for ``comments list``) is a read of the bare
    ``comments`` inventory; ``comments add`` is a write and answers None, as does every
    command whose writes are resolved by name (create/update/close/reopen/dep forms).
    """
    if not isinstance(args, list) or not args or not isinstance(args[0], str):
        return None
    command = args[0]
    if command == 'comments':
        parts = _comments_parts(args)
        if parts is None or parts[0] == 'add':
            return None
        return 'comments list' if parts[0] == 'list' else 'comments'
    if command == 'dep':
        subcommand = _dep_subcommand(args)
        return 'dep %s' % subcommand if subcommand in _DEP_READS else None
    return command if command in READ_FLAGS else None


def _read_flag_refusal(label, flag, value, joined):
    """The sentence refusing a READ flag whose class is not 'plain', or None.

    ``bd ready --claim`` "atomically claim[s] the first ready issue" (bd 1.2.2 ``ready
    --help``) -- that is the row bd chooses, and on a real project the first ready issue
    is the priority-0 merge slot the reviewer saw claimed (kittrial-5bb.113 review).
    ``bd list --watch`` and ``bd show ID --watch`` "Watch for changes and auto-refresh
    display": they never return until the endpoint's 120 second timeout and hold the whole
    project meanwhile (a real measurement saw another actor's work wait 117 seconds;
    kittrial-5bb.138). Both classes are refused before bd is started. A joined value bd
    parses as false leaves the flag off, so it stays a read, exactly as for ``--claim``.
    """
    kind = READ_FLAGS[label].get(flag)
    if kind not in ('write', 'hold'):
        return None
    parsed = _parse_go_bool(value) if joined else True
    if parsed is not None and not parsed:
        return None
    if kind == 'write':
        return ('%s lets bd choose the row it writes, which is not named in this request; '
                'read the rows, then name the one you mean' % shown_token(flag))
    return ('%s waits for changes and does not return until this endpoint times out, holding the '
            'whole project while it waits; read the rows once instead' % shown_token(flag))


def _read_writes(args, label):
    """The sentence refusing a READ invoked with a write-shaped or holding flag, or None.

    The value of a value-taking read flag is consumed, so ``ready -a --claim`` names the
    actor ``--claim`` and stays a read; a short flag's value is not resolved, which can
    only refuse more, never less.

    A short *cluster* is scanned letter by letter: bd's global booleans ``-q``/``-v`` may
    precede a guarded ``-w``, so ``list -qw`` and ``show ID -qw`` are ``--watch`` and must
    be refused (kittrial-5bb.138). Every letter is looked up in this label's guarded short
    flags, and the scan stops at the first letter whose shorthand takes a value, because the
    rest of that token is that value and not flags (``list -nw`` limits by the value ``w``).
    A joined value belongs to the last letter of the cluster, exactly as for a lone ``-w``.
    """
    values = READ_VALUE_FLAGS[label]
    guarded = READ_SHORT_FLAGS.get(label, {})
    parts = label.split()
    short_table = _short_flag_table(parts[0], parts[1] if len(parts) > 1 else None) or {}
    index = len(parts)
    while index < len(args):
        token = args[index]
        if not isinstance(token, str):
            return 'an argument is not text'
        if token == '--':
            return None
        if token.startswith('--'):
            name, joined, value = token.partition('=')
            refusal = _read_flag_refusal(label, name, value, joined)
            if refusal is not None:
                return refusal
            if name in values and not joined:
                index += 1
        elif len(token) > 1 and token.startswith('-'):
            # A short spelling of a classified read flag (`-w` is --watch on list and show),
            # alone or anywhere in a cluster before the first value-taking letter.
            body = token[1:]
            cut = body.find('=')
            letters = body if cut == -1 else body[:cut]
            if not letters:             # `-=x` names no flag, and bd refuses it
                return 'the flag %s is not one this interface can resolve to tasks' % shown_token(token)
            value = '' if cut == -1 else body[cut + 1:]
            for position, letter in enumerate(letters):
                name = guarded.get('-'+letter)
                if name is not None:
                    joined = cut != -1 and position == len(letters) - 1
                    refusal = _read_flag_refusal(label, name, value if joined else '', joined)
                    if refusal is not None:
                        return refusal
                if short_table.get(letter) == 'value':
                    break
        index += 1
    return None


#: Said of an option that is not in the tables, or is none.
NOT_KNOWN = ('unrecognized flag %s for `%s`, so no native write is attempted; check its spelling, and join a value that begins '
             'with a dash to its option: --option=value')
#: Said of an attached text where bd would take the name of its option, or of its file, for an ordinary word.
NO_PLACE = ('an attached text stands %s, where no option can stand; put it after the subcommand, and before a `--`')
#: Said where a command has no such option for a file.
NO_FILE = '; where this command takes a text, give it in the command itself'


def unclear_words(args, attachments=None):
    """Why the words of a raw bd command cannot be told apart for certain, or None.

    Every check reads a command for itself, and so does bd. They can only differ where a word that begins with a dash
    may be the value of the option before it, or where the subcommand is not the first word. Neither is let through, so
    each word means the same to every reader: up to a ``--``, a word that begins with a dash is an option, and nothing
    else is one. Asked once, before the other checks (kittrial-rtuv). A value with a dash is joined to its option:
    ``--title=-5 degrees``.

    bd does not get the words as they stand here: each ``@attachment:N`` becomes the option it was attached for and the
    name of a file. So an attached text is judged as that option, and stands only where an option can stand.
    """
    verb = label = args[0]
    first = 1
    if verb in ('comments', 'dep'):
        while args[first:first + 1] == ['--json']:      # the one option taken before a subcommand
            first += 1
        rest = args[first:]
        if rest and rest[0].startswith('@attachment:'):
            return NO_PLACE % 'before the subcommand'
        if rest and (not rest[0] or rest[0].startswith('-')):
            return ('no native write is made with an option or an empty word before the subcommand; the word after `%s` '
                    'must be the subcommand or a task, and options come after it' % verb)
        word = rest[0] if rest else None
        word = BD_DEP_SUBCOMMAND_ALIASES.get(word) if verb == 'dep' else word if word == 'add' else None
        label = '%s %s' % (verb, word) if word else verb
    known = set().union(WRITE_FLAGS.get(label, ()), READ_FLAGS.get(label, ()), BD_LONG_VALUE_FLAGS.get(label, ()),
                        BD_LONG_BOOL_FLAGS.get(label, ()), BD_GLOBAL_VALUE_FLAGS, BD_GLOBAL_BOOL_FLAGS)
    _, value_long, _ = _command_value_inventory(args)
    letters = _short_flag_table(verb, label.partition(' ')[2] or None) or {}
    waiting = None                                      # the option whose value the next word is
    for at in range(first, len(args)):
        word = args[at]
        attached = word.startswith('@attachment:')
        if attached and waiting is None:
            word = ((attachments or {}).get(word.partition(':')[2]) or {}).get('flag') or '--file'
            if word not in known if word.startswith('--') else letters.get(word[1:]) != 'value':
                return '`%s` takes no attached text as its %s' % (label, shown_token(word)) + NO_FILE
        elif not word.startswith('-'):
            waiting = None
        elif waiting is not None:
            return ('the value of %s begins with a dash, and such a word is read as an option; join the two with an equals '
                    'sign: --option=value' % waiting)
        elif word == '--':
            if any(later.startswith('@attachment:') for later in args[at:]):
                return NO_PLACE % 'after a `--`'
            return None
        elif word.startswith('--'):
            name, joined, _ = word.partition('=')
            if name not in known:
                if name in OPERATOR_ONLY_FILE_FLAGS:
                    return '`%s` has no %s, and a path is not read on the server' % (label, name) + NO_FILE
                return NOT_KNOWN % (shown_token(word), label)
            waiting = name if name in value_long and not joined else None
        else:
            if word == '-' or word.startswith('-='):
                return NOT_KNOWN % (shown_token(word), label)
            for place, letter in enumerate(word[1:].partition('=')[0], 2):
                kind = letters.get(letter)
                if letter == 'f' and kind is None:
                    return '`%s` has no -f, and a path is not read on the server' % label + NO_FILE
                if kind is None or word.startswith('test.', place - 1):     # bd drops what begins with `-test.`
                    return NOT_KNOWN % (shown_token(word), label)
                if kind == 'value':
                    waiting = '-' + letter if place == len(word) else None
                    break
    if waiting is not None:
        return 'the option %s has no value' % waiting
    return None


def write_targets(args, attachments=None):
    """What a bd invocation writes, or None for a read (the table above).

    ``{'command': label, 'targets': [token, ...], 'new_id': id or None, 'refusal':
    sentence or None}``. ``targets`` are the tokens that name existing rows, in order,
    without duplicates; ``new_id`` is the explicit id of a ``create``. ``refusal`` is set
    when the write reaches rows that are not named, or cannot be read reliably.
    """
    if not isinstance(args, list) or not args or not isinstance(args[0], str):
        return None
    command = args[0]
    read = read_invocation_label(args)
    if read is not None:
        refusal = _read_writes(args, read)
        return None if refusal is None else {'command': read, 'targets': [], 'new_id': None,
                                             'refusal': refusal}
    label, targets, new_id, refusal = command, [], None, attachment_value_refusal(args, attachments)
    if command in ('create', 'update', 'close', 'reopen'):
        expanded = expand_bd_attachments(args, attachments) if attachments is not None else args
        flags, operands, unknown = _bd_scan(expanded, command)
        operands = [token for token in operands if not token.startswith('@attachment:')]
        if unknown and refusal is None:
            refusal = 'the flag %s is not one this interface can resolve to tasks' % shown_token(unknown[0])
        for name, value in flags:
            if name in ID_LIST_FLAGS and isinstance(value, str):
                try:
                    targets += _list_flag_ids(name, value)
                except UnreadableList as error:
                    refusal = refusal or error.reason
            elif name in _ID_VALUE_FLAGS and isinstance(value, str) and value.strip():
                targets += _id_pieces(value)
        if command == 'create':
            ids = [value for name, value in flags if name == '--id']
            if len(ids) > 1 or (ids and not isinstance(ids[0], str)):
                refusal = refusal or 'give --id once'
            elif ids:
                new_id = ids[0]
            named = {name for name, _ in flags}
            if named & {'--file', '-f', '--graph'}:
                refusal = refusal or ('creating several tasks from a file names no task here; create them one by one')
        else:
            targets = operands + targets
            if not operands:
                refusal = refusal or ('name the task: with no id bd acts on the task it touched last, which is not '
                                      'named in this request')
            if command == 'close':
                for flag in ('--claim-next', '--continue'):
                    if _true_flag(flags, flag):
                        refusal = refusal or ('%s lets bd choose the next task, which is not named in this request; '
                                              'close the task, then claim the next one by its id' % flag)
    elif command == 'comments':
        parts = _comments_parts(args)
        if parts is None or parts[0] != 'add':
            return None
        label = 'comments add'
        target = comment_target(args)
        if target is None:
            refusal = 'name the task the comment is for'
        else:
            targets.append(target)
    elif command == 'dep':
        subcommand = _dep_subcommand(args)
        if subcommand in _DEP_READS:
            return None
        label = 'dep %s' % subcommand if subcommand else 'dep'
        targets, refusal = _dep_targets(args, attachments)
        if refusal is None and not targets:
            return None                      # `bd dep` alone prints its help
    else:
        return None
    ordered = []
    for token in targets:
        if token not in ordered:
            ordered.append(token)
    return {'command': label, 'targets': ordered, 'new_id': new_id, 'refusal': refusal}


# Machine records are canonical UTF-8 with `\n` line endings. A client that
# prepends a UTF-8 BOM or sends CRLF produces a body the strict parsers ignore,
# so a "lookalike" acceptance/revision record would otherwise be posted as
# ordinary prose (kittrial-pth.26 review: BOM/CRLF lookalikes pass as ordinary
# comments). The raw path refuses such a body too: one reserved-prefix view is
# computed by dropping a single leading BOM and folding CRLF to LF, and a match
# there is reserved. Legitimate writers emit exact canonical bytes, so nothing
# valid is refused (a BOM/CRLF plan registration was never canonical).
def _reserved_prefix_view(body):
    """Drop one leading BOM and fold CRLF, for lookalike-prefix matching."""
    view = body[1:] if body.startswith('\ufeff') else body
    if '\r\n' in view:
        view = view.replace('\r\n', '\n')
    return view


def reserved_match(body):
    """Return (prefix, kind, operation) for a reserved body, else None.

    A body that is a reserved prefix only after dropping a leading BOM or
    folding CRLF is matched as well, so a lookalike cannot slip through as
    ordinary prose.
    """
    if not isinstance(body, str):
        return None
    for view in (body, _reserved_prefix_view(body)):
        if view.startswith('Kind: requirement-owner-'):
            return ('Kind: requirement-owner-', 'owner requirement record', 'the owner requirements page')
        for prefix, kind, operation in RESERVED:
            if view.startswith(prefix):
                return (prefix, kind, operation)
        versioned = _RECORD_KIND_ANY_VERSION.match(view)
        if versioned:
            kind, operation = _RECORD_KIND_RESERVATIONS[versioned.group(1)]
            return (versioned.group(0), kind, operation)
        # A lookalike of a record family that carries no version line (`Kind: owner-answer-v1`
        # without its newline, `-vx`, `-v1x`) is hidden from history by is_record_comment, so the
        # raw write is refused as well: one family list for both (kittrial-5bb.171 item 3).
        for family in RECORD_COMMENT_FAMILIES:
            if view.startswith(family):
                key = next((k for k in _RECORD_KIND_RESERVATIONS if ('Kind: %s-' % k).startswith(family)
                            or family.startswith('Kind: %s-' % k)), None)
                kind, operation = _RECORD_KIND_RESERVATIONS[key]
                return (family, kind, operation)
        for family in RESERVED_LOOKALIKE_FAMILIES:
            if view.startswith(family):
                # Reported as the RESERVED entry of that family (its kind and operation text).
                _, kind, operation = next(entry for entry in RESERVED if entry[0].startswith(family))
                return (family, kind, operation)
    return None


def is_legitimate_writer(body, actor=None, task=None):
    """True when a reserved-prefix body is a validated supported raw write.

    worker_gate plan registrations written through their documented route carry
    exact canonical bytes bound to the requesting actor/task; those must pass.
    Handoff, requirement revision and requirement acceptance records are never
    legitimate on the raw path: they use structured operations whose authority
    (ownership, kind/key/state, F3 acceptance evidence) cannot be established
    from self-asserted comment fields. Without actor/task context (pure helper
    use) only context-free canonical validity is checked; the endpoint always
    supplies context and fails closed on mismatch.
    """
    if not isinstance(body, str):
        return False
    if body.startswith(PLAN_PREFIX):
        payload = parse_plan_body(body)
        if payload is None:
            return False
        if actor is not None and payload.get('actor') != actor:
            return False
        if task is not None and payload.get('task') != task:
            return False
        return True
    if body.startswith(HANDOFF_PREFIX) or body.startswith(HANDOFF_COMPLETE_PREFIX):
        # Handoff authority cannot be established from self-asserted comment
        # fields: verified handoff writes go through the structured handoff
        # operation (internal run path, ownership-checked). Raw endpoint
        # handoff records are rejected unconditionally.
        return False
    if body.startswith(REQUIREMENT_PREFIX):
        # Requirement revisions are written only through the dedicated
        # requirement_records.py operation (internal run path, kind/key/state
        # and F3 acceptance authority checked). Raw endpoint revision comments
        # are rejected unconditionally, even canonical ones: a canonical
        # accepted revision must not be postable by an arbitrary actor.
        return False
    if body.startswith(ACCEPTANCE_PREFIX):
        # Durable F3 acceptance evidence is written only by the operator
        # acceptance route (admin.py requirement-apply) bound to the exact
        # revision hash; a self-asserted acceptance comment must never pass.
        return False
    if body.startswith(VOID_PREFIX):
        # Operator authority cannot be established from self-asserted comment
        # fields: a void record carries only its own payload, and its native
        # author is whatever `bd` was told at write time. Verified voids are
        # written by the host-side structured operation (admin.py void-record,
        # under the project lock); every raw path stays rejected, exactly like
        # handoff records.
        return False
    if body.startswith(REVERT_PREFIX):
        # Same reasoning for the audited integration revert record: operator
        # authority comes from the deployment allowlist and the host-side
        # admin.py revert-record command, never from the record's own fields.
        return False
    return False


def handoff_context_ok(identity, actor, task):
    """Bind handoff records to the actual request: no self-asserted authority.

    The payload's task must equal the comment target; the initiator or the
    recipient must equal the requesting actor (the endpoint already
    authenticates actor as a trusted-team attribution string, and the
    structured handoff operation additionally checks current ownership).
    operator=true never confers authority through the raw path: without an
    actor binding it stays rejected.
    """
    payload = identity.get('payload', {})
    if task is not None and payload.get('task') != task:
        return False
    if actor is not None:
        if payload.get('from_actor') != actor and payload.get('to_actor') != actor:
            return False
        if identity.get('operator') and payload.get('from_actor') != actor:
            return False
    return True


def raw_comment_bodies(args, attachments):
    """Collect (body, source) pairs from a raw `comments add` request.

    Pure helper so the endpoint guard is unit-testable without fcntl.
    Returns [] for non-`comments add` commands. The bd command is parsed
    structurally, so global flags before `add` (`comments --json add TASK
    BODY`) and flags anywhere after the operand are handled; `-f/--file`
    values are consumed as paths, not bodies. An unrecognized flag, or an
    attachment token placed before the subcommand, is ambiguous and rejected
    before any native write.
    """
    parts = _comments_parts(args)
    if parts is None or parts[0] != 'add':
        return []
    if not isinstance(attachments, dict):
        attachments = {}
    bodies = []
    # Transported file inputs arrive as @attachment: tokens.
    remaining = []
    for token in parts[1]:
        if isinstance(token, str) and token.startswith('@attachment:'):
            key = token.partition(':')[2]
            item = attachments.get(key)
            if isinstance(item, dict) and isinstance(item.get('text'), str):
                bodies.append((item['text'], 'file-transport'))
        else:
            remaining.append(token)
    # Positional bodies: every operand after `comments add TASK`. bd stores one text and drops the others without a word:
    # which one is bd's choice, so each is judged, beside an attached text too (kittrial-rtuv).
    bodies.extend((token, 'positional') for token in remaining[1:] if isinstance(token, str))
    return bodies


def check_raw_request(args, attachments, actor=None, task=None):
    """Reject a raw `comments add` request carrying a forged reserved body.

    Context-bound: supported records must match the requesting actor and
    the resolved comment target. When the target is unresolvable and any
    body carries a reserved prefix, fail closed.
    """
    bodies = raw_comment_bodies(args, attachments)
    if task is None:
        task = comment_target(args)
    for body, source in bodies:
        if task is None and reserved_match(body) is not None:
            raise ValueError(
                'Refusing raw %s comment: unresolvable comment target for '
                'reserved record; use the dedicated structured operation.'
                % (source,))
        check_comment_body(body, source, actor=actor, task=task)


def check_comment_body(body, source, actor=None, task=None):
    """Reject forged reserved machine-record bodies with an actionable error."""
    match = reserved_match(body)
    if match is None:
        return
    if is_legitimate_writer(body, actor=actor, task=task):
        return
    _, kind, operation = match
    raise ValueError(
        'Refusing raw %s comment (%s): reserved %s write with '
        'structured validation; use %s. Ordinary prose remains valid.'
        % (source, kind, kind, operation)
    )


# ---------------------------------------------------------------------------
# HTTP-allocated actor ids (kittrial-5bb.70)
# ---------------------------------------------------------------------------
# The ids the HTTP service allocates and acts under (http_auth: `usr_` / `agent_` + 16
# hex), also as the head of a credential's sub-actor. They are reserved for that
# service: readers treat a proposal record authored under one as written with HTTP
# authority (proposal_records.disposition_authority, entry_view).
HTTP_ACTOR = re.compile(r'(?:usr|agent)_[0-9a-f]{16}(?:/.*)?')


def refuse_http_actor(actor, launched_by_service):
    """Refuse a declared actor that has an HTTP id shape, on every endpoint action,
    unless the endpoint was launched by the HTTP service.

    `launched_by_service` is the endpoint's `authority_config is not None`: it is true
    only when the process was started with `--authority-store`, a command-line flag the
    HTTP service passes and request data cannot set. A caller confined to the endpoint
    command (an authorized_keys `command=` entry that ignores the caller's command
    line) therefore cannot assert it. A caller with a shell on the service account can
    start the endpoint however it likes; that caller is inside the trust boundary of
    every check in this kit.
    """
    if launched_by_service or not isinstance(actor, str):
        return
    if any(ord(character) < 0x21 or ord(character) > 0x7e for character in actor):
        # kittrial-5bb.454 (the trust boundary): white space, a control character or anything outside printable
        # ASCII (look-alikes and confusables of an HTTP id included) is never a host actor.
        raise ValueError('Actor %s holds a space or a character outside plain ASCII; declare your own session actor '
                         'in plain letters, digits and . _ @ / -' % ascii(actor[:40]))
    if http_actor_like(actor):
        raise ValueError('Actor %s has the shape of an HTTP account or agent id, which only the HTTP service '
                         'acts under; declare your own session actor' % actor[:40])


def http_actor_like(actor):
    """Whether a name reads as an HTTP account or agent id: the exact shape (``usr_`` or ``agent_`` and 16 lowercase
    hex, alone or with ``/label``), or, once normalised (NFKC, case folded, surrounding space removed), any name that
    begins with ``usr_`` or ``agent_``, however the rest is written (kittrial-5bb.454, the trust boundary: an
    HTTP-shaped ``created_by`` is trusted as written by the web service, so no host route may write a look-alike)."""
    if not isinstance(actor, str):
        return False
    if HTTP_ACTOR.fullmatch(actor):
        return True
    import unicodedata
    folded = unicodedata.normalize('NFKC', actor).strip().casefold()
    return folded.startswith(('usr_', 'agent_'))
