"""Service-only owner adapter and member reads for project requirements.

The host adapter still checks the operator allowlist. This adapter supplies its
own validated hooks to the same native mutation engine; operator=True is never
used to impersonate host authority.
"""
import json
from field_limits import DESCRIPTION_MAX
import hashlib
import os
import re
import stat
from datetime import datetime, timezone
from dataclasses import dataclass

import keyed_records as core
import requirement_governance as governance
import requirement_owner_records as owner_records
import requirement_records as records
import requirement_terminal as terminal
import record_json
from coordination import atomic, identifier
from http_authority import REQUIREMENT_EDITOR_REFUSED
from requirements import canonical_bytes, content_hash

JOURNAL = '.requirement-owner-requests'
RECOVERY_READ_ERROR = 'Requirement operation receipt is unreadable. Ask the host operator to reconcile it.'
RECOVERY_WRITE_ERROR = 'Failed creation recovery could not be completed. Reload; if it still fails, ask the host operator.'
RECOVERY_RELOAD_ERROR = 'Failed creation recovery could not be read now. Reload; if it still fails, ask the host operator.'
NOTHING_WRITTEN = 'No creation receipt was written. Clear this failed creation, then start a new creation.'
EMPTY_CREATION_ERROR = ('Cannot clear this failed creation. Reload the requirements; '
                        'if the creation is still incomplete, ask the host operator to reconcile it.')
RECOVERY_PUBLIC_ERRORS = {
    EMPTY_CREATION_ERROR,
    EMPTY_CREATION_ERROR + ' Native absence cannot be proved from this read.',
    EMPTY_CREATION_ERROR + ' A native row already carries this request.',
    'Failed creation recovery changed; reload before trying again',
    'No failed creation was found; ask the host operator to reconcile it',
    'Only the owner account that attempted this creation can clear it',
    'The original creation identity cannot be verified; ask the host operator',
    'The original creation is not recoverable; ask the host operator',
    'This failed creation needs host operator reconciliation.',
    'This project uses governed requirements. Ask its owner to enable simple editing.',
    'Owner recovery receipts need host operator repair',
    REQUIREMENT_EDITOR_REFUSED,
    'Requirements editing needs the signed-in project owner',
    'Unsupported requirements fields or action',
    'Requirements action needs its attached content',
    'Requirement title must contain 1 to 200 characters',
    'Requirement description must contain 1 to 20000 characters',
    RECOVERY_READ_ERROR, RECOVERY_WRITE_ERROR, RECOVERY_RELOAD_ERROR, NOTHING_WRITTEN,
}


def recovery_error(error, message=RECOVERY_READ_ERROR):
    """Only our fixed public sentences may cross this recovery boundary."""
    text = str(error).strip()
    return text if text in RECOVERY_PUBLIC_ERRORS else message


def read_owner_receipt(path, missing=False):
    """A FIFO/raced special file must never block the canonical locks."""
    from requirements import _unique_object
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(RECOVERY_READ_ERROR)
        def validate(opened):
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError(RECOVERY_READ_ERROR)
        from admin import read_regular_text
        payload = read_regular_text(path, limit=1024 * 1024, raw=True, validate=validate)
    except FileNotFoundError:
        if missing:
            return None
        raise ValueError(RECOVERY_READ_ERROR) from None
    except (OSError, ValueError):
        # Classify an unreadable receipt before the guarded effect can mistake
        # the filesystem exception for an uncertain canonical write.
        raise ValueError(RECOVERY_READ_ERROR) from None
    try:
        receipt = record_json.loads(payload.decode('utf-8'), object_pairs_hook=_unique_object)
        canonical_bytes(receipt)
        return validate_receipt(receipt)
    except (ValueError, OSError):
        raise ValueError(RECOVERY_READ_ERROR) from None


def validate_receipt(receipt):
    """Legacy receipts remain valid; optional decision bindings are strict."""
    core.validate_receipt(receipt)
    if receipt.get('operation') in ('withdraw', 'supersede') or 'owner_state' in receipt or 'owner_state_reason' in receipt:
        from requirement_terminal import validate_receipt as validate_terminal_receipt
        validate_terminal_receipt(receipt)
    if 'creation_metadata' in receipt:
        metadata = receipt['creation_metadata']
        if (not isinstance(metadata, dict) or set(metadata) != {'title', 'at'}
                or receipt.get('operation') != 'draft' or receipt.get('revision') != 1
                or not isinstance(metadata['title'], str) or not 1 <= len(metadata['title']) <= 200
                or '\0' in metadata['title']):
            raise ValueError('Invalid creation recovery metadata')
        core_stamp(metadata['at'])
    if 'prewrite_identity' in receipt:
        identity = receipt['prewrite_identity']
        if (not isinstance(identity, dict) or set(identity) != {'project', 'operation_id', 'account_id', 'request_sha256'}
                or identity['account_id'] != receipt.get('actor') or receipt.get('id') is not None
                or receipt.get('operation') != 'draft' or receipt.get('revision') != 1
                or receipt.get('sha256') != content_hash({'prewrite_identity': identity})):
            raise ValueError('Invalid missing creation receipt identity')
        identifier(identity['project']); identifier(identity['operation_id'])
        governance.digest(identity['request_sha256'])
    if 'owner_decision' in receipt:
        binding = owner_records.validate(receipt['owner_decision'])
        if (binding['account_id'] != receipt.get('actor')
                or binding['id'] != receipt.get('id')
                or binding['revision'] != receipt.get('revision')
                or receipt.get('operation') != 'revise'):
            raise ValueError('Owner decision does not match its receipt')
        if receipt.get('acceptance') is not None:
            expected = dict(binding['decision'], record_sha256=binding['record_sha256'])
            if receipt['acceptance'] != expected:
                raise ValueError('Owner decision conflicts with completed acceptance')
    if 'release_history' in receipt:
        history = receipt['release_history']
        if (receipt['status'] != 'released' or receipt.get('id') is not None
                or receipt.get('operation') != 'draft' or receipt.get('revision') != 1
                or not isinstance(history, list) or len(history) != 1
                or 'owner_decision' in receipt or receipt.get('acceptance') is not None):
            raise ValueError('Invalid empty owner creation release')
        audit = history[0]
        fields = {'schema_version', 'project', 'account_id', 'operation_id',
                  'prior_receipt_sha256', 'reason', 'at', 'sha256'}
        if not isinstance(audit, dict) or set(audit) != fields or type(audit['schema_version']) is not int or audit['schema_version'] != 1:
            raise ValueError('Invalid owner creation release audit')
        governance.project_name(audit['project']); identifier(audit['operation_id'])
        governance.digest(audit['prior_receipt_sha256']); governance.digest(audit['sha256'])
        if (audit['account_id'] != receipt.get('actor')
                or not isinstance(audit['account_id'], str)
                or not owner_records.HUMAN.fullmatch(audit['account_id'])
                or not isinstance(audit['reason'], str) or not 1 <= len(audit['reason'].strip()) <= 1000
                or not isinstance(audit['at'], str) or not audit['at'].strip()
                or content_hash(audit) != audit['sha256']):
            raise ValueError('Invalid owner creation release audit binding')
    return receipt


def core_stamp(value):
    if not isinstance(value, str):
        raise ValueError('Invalid creation recovery time')
    try:
        datetime.strptime(value, core.STAMP)
    except ValueError:
        raise ValueError('Invalid creation recovery time') from None
    return value


def missing_creation_receipt(entry, context, operation):
    """Terminal-cache identity from the original journal, not an invented payload hash."""
    if (entry.get('principal') != 'owner-account:' + context.account_id
            or entry.get('route') != 'requirements.create' or entry.get('actor') != context.account_id
            or entry.get('state') not in ('unknown', 'in_progress')):
        raise ValueError('The original creation identity cannot be verified; ask the host operator')
    identity = dict(project=context.project, operation_id=operation, account_id=context.account_id,
                    request_sha256=entry['request_hash'])
    saved = dict(sha256=content_hash({'prewrite_identity': identity}), status='pending',
                 actor=context.account_id, operation='draft', revision=1, prewrite_identity=identity)
    return validate_receipt(saved)


def receipt_sha256(receipt):
    return hashlib.sha256(canonical_bytes(receipt)).hexdigest()


def creation_request_labels(run):
    """One complete export/membership proof and request index per read."""
    rows = records.read_rows(run)
    ids = record_json.native_ids(run)
    row_ids = [row.get('id') for row in rows]
    if (any(not isinstance(value, str) or not value for value in row_ids)
            or len(row_ids) != len(set(row_ids)) or set(row_ids) != ids
            or any(row.get('malformed') or not isinstance(row.get('labels', []), list)
                   or any(not isinstance(label, str) for label in row.get('labels', [])) for row in rows)):
        raise ValueError(EMPTY_CREATION_ERROR + ' Native absence cannot be proved from this read.')
    return {label for row in rows for label in row.get('labels', []) if label.startswith('request:')}


def empty_creation(receipt, context, operation_id, run, native_labels=None):
    """Prove no native row was allocated; caller holds both canonical locks."""
    validate_receipt(receipt)
    message = EMPTY_CREATION_ERROR
    if (receipt.get('actor') != context.account_id or receipt['status'] != 'pending'
            or receipt.get('operation') != 'draft' or receipt.get('revision') != 1
            or receipt.get('id') is not None or receipt.get('created')
            or receipt.get('acceptance') is not None or 'owner_decision' in receipt):
        raise ValueError(message)
    if native_labels is None:
        native_labels = creation_request_labels(run)
    label = 'request:' + content_hash({'operation_id': operation_id})
    if label in native_labels:
        raise ValueError(message + ' A native row already carries this request.')


def recovery_projection(project_path, context, run):
    from http_authority import OperationJournal, journal_path
    path = project_path / JOURNAL
    if path.is_symlink():
        raise ValueError('Owner recovery receipts need host operator repair')
    journal = OperationJournal(journal_path(project_path))
    snapshot = journal.pending_owner_creates_snapshot('owner-account:' + context.account_id)
    candidates = snapshot['items']
    items = []
    native_labels = None
    native_error = None
    native_loaded = False
    for entry in candidates:
        operation = entry['operation_id']
        item = {'operation_id': operation, 'can_clear': False}
        try:
            receipt = core.receipt_path(path, content_hash({'operation_id': operation}), 'requirement')
            saved = read_owner_receipt(receipt, missing=True)
            if saved is None:
                saved = missing_creation_receipt(entry, context, operation)
                item['message'] = NOTHING_WRITTEN
            if saved.get('actor') != context.account_id or saved.get('operation') != 'draft':
                raise ValueError(RECOVERY_READ_ERROR)
            item['expected_receipt_sha256'] = receipt_sha256(saved)
            if 'creation_metadata' in saved:
                item.update(title=saved['creation_metadata']['title'], at=saved['creation_metadata']['at'])
            elif type(entry.get('at')) in (int, float) and 0 <= entry['at'] <= 253402300799:
                item['at'] = datetime.fromtimestamp(entry['at'], timezone.utc).strftime(core.STAMP)
            if journal.expired(entry):
                raise ValueError('This failed creation needs host operator reconciliation.')
            if saved['status'] == 'released' and 'release_history' in saved:
                audit = saved['release_history'][0]
                if audit['project'] != context.project or audit['operation_id'] != operation:
                    raise ValueError('This failed creation needs host operator reconciliation.')
                item.update(expected_receipt_sha256=audit['prior_receipt_sha256'], reason=audit['reason'])
            else:
                if not native_loaded:
                    native_loaded = True
                    try:
                        native_labels = creation_request_labels(run)
                    except (ValueError, OSError) as error:
                        native_error = recovery_error(error, RECOVERY_RELOAD_ERROR)
                if native_error:
                    raise ValueError(native_error)
                empty_creation(saved, context, operation, run, native_labels=native_labels)
            item['can_clear'] = True
        except (ValueError, OSError) as error:
            item['message'] = recovery_error(error)
        items.append(item)
    return {'items': items, 'listed': len(items), 'total': snapshot['total'],
            'truncated': snapshot['total'] > len(items)}


def release_creation(project_path, context, body, run, runner):
    """Retain an audited terminal receipt, then close the original uncertain intent."""
    from http_authority import OperationJournal, journal_path, stamp_write
    operation = body['original_operation_id']
    if (project_path / JOURNAL).is_symlink():
        # The same sentence the GET already gives: this is host repair, not a
        # failed creation recovery.
        raise ValueError('Owner recovery receipts need host operator repair')
    path = core.receipt_path(core.journal_dir(project_path, JOURNAL),
                             content_hash({'operation_id': operation}), 'requirement')
    journal = OperationJournal(journal_path(project_path)); entry = journal.lookup(operation)
    if (entry is None or entry.get('principal') != 'owner-account:' + context.account_id
            or entry.get('route') != 'requirements.create'):
        raise ValueError('The original creation identity cannot be verified; ask the host operator')
    saved = read_owner_receipt(path, missing=True)
    if saved is None:
        saved = missing_creation_receipt(entry, context, operation)
    if saved.get('actor') != context.account_id:
        raise ValueError('Only the owner account that attempted this creation can clear it')
    if saved['status'] == 'released' and 'release_history' in saved:
        audit = saved['release_history'][0]
        if (audit['project'] != context.project or audit['operation_id'] != operation
                or audit['reason'] != body['reason']
                or audit['prior_receipt_sha256'] != body['expected_receipt_sha256']):
            raise ValueError('Failed creation recovery changed; reload before trying again')
    else:
        if entry.get('state') not in ('unknown', 'in_progress') or journal.expired(entry):
            raise ValueError('The original creation is not recoverable; ask the host operator')
        if receipt_sha256(saved) != body['expected_receipt_sha256']:
            raise ValueError('Failed creation recovery changed; reload before trying again')
        empty_creation(saved, context, operation, run)
        audit = dict(schema_version=1, project=context.project, account_id=context.account_id,
                     operation_id=operation, prior_receipt_sha256=body['expected_receipt_sha256'],
                     reason=body['reason'], at=core.now())
        audit['sha256'] = content_hash(audit)
        saved = dict(saved, status='released', release_history=[audit])
        validate_receipt(saved); runner.wrote = True; atomic(path, saved)
    # The retained released receipt also refuses any reuse after journal expiry.
    if entry.get('state') in ('unknown', 'in_progress'):
        runner.wrote = True; journal._actor = entry.get('actor'); journal._route = entry['route']
        journal.complete(operation, stamp_write({'returncode': 2, 'stdout': '',
            'stderr': 'Failed creation was cleared without a native write. Start a new creation.'}),
            entry['request_hash'], entry['principal'])
    return {'released': True, 'audit': audit}


@dataclass(frozen=True)
class OwnerContext:
    project: str
    account_id: str
    governance: dict
    terminal_window: dict = None
    #: The agent acting for ``account_id`` through its credential, or None for a person
    #: (kittrial-5bb.278). The record keeps naming the human account; the agent and its
    #: grant are recorded in the service audit.
    agent_id: str = None
    grant: dict = None
    role: str = 'owner'


def owner_context(project_path, project, request, authority_config, simple=True):
    """Check the live requirement editor on this project, at effect time.

    Called under run_guarded's authority lock. A preflight may call it too, but that
    cannot replace this effect-time check. Never use caller store/lock paths.

    A project's coordinator edits requirements exactly as its owner does, and an agent
    holding that project's coordinator grant edits through its own credential
    (kittrial-5bb.278); :func:`http_authority.requirement_editor` is the one rule for both
    the web service and this endpoint. The account the record names is always the human
    account, so every stored receipt and evidence record keeps its existing schema.
    """
    from http_authority import AuthorityDenied, file_lock, read_state, requirement_editor
    from project_creation import service_descriptor
    descriptor = service_descriptor(request, authority_config, 'owner-requirements')
    if descriptor.get('project') != project or not owner_records.HUMAN.fullmatch(request['actor']):
        raise ValueError(REQUIREMENT_EDITOR_REFUSED)
    # The preflight runs before run_guarded takes this lock. On Windows an
    # open authority reader prevents the service's atomic state replacement.
    # Share its existing lock; effect-time calls already hold it re-entrantly.
    with file_lock(authority_config.lock):
        state = read_state(authority_config.store)
    try:
        editor = requirement_editor(state, project, descriptor)
    except AuthorityDenied as denied:
        # The refusal is a plain sentence here: the endpoint answers rc 2 with it.
        raise ValueError(denied.message) from None
    account = editor['account_id']
    current = governance.current(project_path, project)
    if simple and current['mode'] != 'simple':
        raise ValueError('This project uses governed requirements. Ask its owner to enable simple editing.')
    from requirement_terminal import write_window
    return OwnerContext(project, account, current, write_window(
        descriptor.get('now'), authority_config.terminal_endpoint_timeout),
        agent_id=editor['agent_id'], grant=editor['grant'], role=editor['role'])


def checked_body(body, action):
    allowed = {'create': {'kind', 'parent', 'title', 'description', 'key'},
               'revise': {'expected_revision', 'expected_sha256', 'title', 'description'},
               'accept': {'expected_revision', 'expected_sha256', 'pointer'},
               'withdraw': {'expected_revision', 'expected_sha256', 'expected_state_sha256', 'reason'},
               'supersede': {'expected_revision', 'expected_sha256', 'expected_state_sha256', 'reason', 'successor'},
               'release': {'original_operation_id', 'expected_receipt_sha256', 'reason'},
               'finish': {'original_operation_id', 'expected_receipt_sha256', 'confirm'},
               'abandon': {'original_operation_id', 'expected_receipt_sha256', 'reason'},
               'governance': {'mode', 'expected_revision', 'expected_sha256'}}
    if action not in allowed or not isinstance(body, dict) or set(body) - allowed[action]:
        raise ValueError('Unsupported requirements fields or action')
    if action in ('release', 'finish', 'abandon'):
        identifier(body.get('original_operation_id')); governance.digest(body.get('expected_receipt_sha256'))
        if 'confirm' in body and body['confirm'] is not True:
            raise ValueError('Finish confirmation must be true')
        if action != 'finish' and (not isinstance(body.get('reason'), str) or not body['reason'].strip() or not 1 <= len(body['reason']) <= 1000
                or '\0' in body['reason']):
            raise ValueError('Explain why this transition should be abandoned (1 to 1000 characters)' if action == 'abandon'
                             else 'Explain why this failed creation should be cleared (1 to 1000 characters)')
    elif action != 'create':
        if 'expected_sha256' not in body:
            raise ValueError('Expected requirements hash is required; reload and try again')
        expected = body.get('expected_revision')
        if type(expected) is not int or expected < (0 if action == 'governance' else 1):
            raise ValueError('Invalid expected requirements revision')
        if expected:
            governance.digest(body.get('expected_sha256'))
        elif body.get('expected_sha256') is not None:
            raise ValueError('Missing requirements governance has no hash')
    if 'pointer' in body:
        pointer = body['pointer']
        if (not isinstance(pointer, str)
                or not (re.fullmatch(r'orchestra:room/r-[0-9a-f]{12}#[0-9]{1,12}\Z', pointer)
                        or re.fullmatch(r'orchestra:interview/iv-[0-9a-f]{12}#[1-9][0-9]{0,11}\Z', pointer))):
            raise ValueError('Invalid room evidence pointer')
    for field, limit in (('title', 200), ('description', DESCRIPTION_MAX)):
        if field in body and (not isinstance(body[field], str) or not body[field].strip()
                              or len(body[field]) > limit or '\0' in body[field]):
            raise ValueError('Requirement %s must contain 1 to %d characters' % (field, limit))
    if action in ('withdraw', 'supersede'):
        if 'expected_state_sha256' not in body:
            raise ValueError('Expected requirement state hash is required; reload and try again')
        if body['expected_state_sha256'] is not None:
            governance.digest(body['expected_state_sha256'])
        if (not isinstance(body.get('reason'), str) or not body['reason'].strip() or not 1 <= len(body['reason']) <= 1000
                or '\0' in body['reason']):
            raise ValueError('Explain this requirement change (1 to 1000 characters)')
        if action == 'supersede':
            from export_requirements import exact_reference
            exact_reference(body.get('successor')); identifier(body['successor']['id'])
    return dict(body)


def create_decision(run, title, description, identity):
    """Create the one native decision issue both requirement and room acceptance use.

    ``run`` is the endpoint's NativeRunner; the row is created with the same labels, the
    same dry-run preflight and the same guarded write as before (kittrial-5bb.388 plan:
    one builder for requirement acceptance and room decisions).  ``identity`` is the
    deterministic content identity; the label names it, so a retry is visible rather than
    silently duplicated.
    """
    label = 'owner-requirement-decision:' + identity
    args = ['create', '--title', title, '--description', description, '--type', 'decision',
            '--no-inherit-labels', '--labels', label, '--json']
    run(args + ['--dry-run'])
    decision = record_json.loads(run(args))
    if not isinstance(decision, dict) or not decision.get('id'):
        raise ValueError('Generated decision outcome is uncertain; reconcile the operation')
    decision_id = decision['id']
    identifier(decision_id)
    return decision_id


def _spec(context, body, action, operation_id, prior=None, run=None):
    """Closed content hooks; authority and generated fields are never payload fields."""
    values = {name: getattr(records.SPEC, name) for name in core.RecordSpec.VALUES + core.RecordSpec.HOOKS}
    values.update(journal=JOURNAL, acceptance_prefix=owner_records.ACCEPTANCE_PREFIX,
                  apply_command='the owner requirements page',
                  reconcile_command='the owner requirements operation',
                  refuse_before_journal=lambda payload, operator: None)
    stage = {}

    def validate(payload, operator):
        if operator:
            raise ValueError('Owner requirements adapter does not use host operator authority')
        # The standard content schema remains unchanged; only this adapter's
        # generated target state is checked separately from contributor authority.
        records.validate_payload(dict(payload, acceptance_state='draft'))

    def build(payload, task, existing):
        if action == 'create':
            return 1, records.requirement_record(payload, task, 1)
        expected = body['expected_revision']
        previous = existing.get(expected)
        if previous is None or previous['sha256'] != body['expected_sha256']:
            raise ValueError('Requirements changed. Reload and try again.')
        revision = expected + 1
        record = records.requirement_record(payload, task, revision)
        newest = max(existing) if existing else 0
        if newest != expected and (newest != revision or existing.get(revision) != record):
            raise ValueError('Requirements changed. Reload and try again.')
        return revision, record

    def check_acceptance(payload, existing, record, operator, row):
        prior_owner = owner_records.existing_acceptances(row)
        # Read every host/owner evidence ledger before a write, including drafts.
        host = records._host_acceptances(row)
        if action != 'accept':
            return None
        if record['revision'] in host:
            raise ValueError('Requirements changed. Reload and try again.')
        prior_evidence = prior_owner.get(record['revision'])
        if prior_evidence is not None:
            if (prior_evidence['account_id'] != context.account_id or prior_evidence['project'] != context.project
                    or prior_evidence['operation_id'] != operation_id
                    or prior_evidence['record_sha256'] != record['sha256']
                    or prior_evidence['governance'] != context.governance):
                raise ValueError('Requirements changed. Reload and try again.')
            stage['at'] = prior_evidence['at']
            decision = prior_evidence['decision']['decision_id']
        else:
            stage['at'] = core.now()
            # A placeholder only during zero-write preflight; it is replaced by
            # the generated native decision before any evidence is written.
            decision = 'pending-' + content_hash({'operation_id': operation_id})[:24]
        if prior and 'owner_decision' in prior:
            binding = prior['owner_decision']
            if (binding['project'] != context.project or binding['operation_id'] != operation_id
                    or binding['governance'] != context.governance
                    or binding['record_sha256'] != record['sha256']
                    or binding['id'] != record['id'] or binding['revision'] != record['revision']):
                raise ValueError('Owner decision binding does not match this acceptance')
            stage['at'] = binding['at']
            decision = binding['decision']['decision_id']
            native_decision = records.find(records.read_rows(run), decision)
            if native_decision is None or native_decision.get('malformed'):
                raise ValueError('Recorded requirement decision is missing or unreadable; '
                                 'keep this operation unknown and ask the host operator to reconcile it')
        return {'record_sha256': record['sha256'], 'decision_id': decision,
                'owners': [context.account_id], 'approvers': [context.account_id],
                'policy': 'any-owner', 'evidence': decision}

    def before_evidence(run, task, revision, record, actor, bound, receipt):
        identity = content_hash({'owner_requirement_decision': operation_id})
        title = 'Accept requirement ' + task
        description = ('## Decision\nAccept the exact requirement content.\n\n## Rationale\n'
                       'The project owner or a project coordinator accepted this content in '
                       'simple mode.\n\n'
                       '## Alternatives Considered\nLeave it as a draft.\n\n'
                       'Requirement: %s revision %d sha256 %s\n' % (task, revision, record['sha256']))
        if body.get('pointer'):
            description += '\n' + body['pointer'] + '\n'
        saved = read_owner_receipt(receipt)
        if 'owner_decision' in saved:
            decision_id = saved['owner_decision']['decision']['decision_id']
            decision = records.find(records.read_rows(run), decision_id)
            if decision is None or decision.get('malformed'):
                raise ValueError('Recorded requirement decision is missing or unreadable; '
                                 'keep this operation unknown and ask the host operator to reconcile it')
        else:
            decision_id = create_decision(run, title, description, identity)
            saved['owner_decision'] = owner_records.acceptance(
                context.project, record, actor, operation_id, context.governance,
                decision_id, stage['at'])
            validate_receipt(saved)
            atomic(receipt, saved)
        return dict(bound, decision_id=decision_id, evidence=decision_id)

    def receipt_metadata(receipt):
        if receipt is None:
            return {'creation_metadata': {'title': body['title'], 'at': core.now()}} if action == 'create' else {}
        validate_receipt(receipt)
        return {name: receipt[name] for name in ('owner_decision', 'creation_metadata') if name in receipt}

    def acceptance_evidence(bound, task, revision, record, actor):
        evidence = owner_records.acceptance(context.project, record, actor, operation_id,
                                            context.governance, bound['decision_id'], stage['at'])
        return evidence, owner_records.body(evidence)

    def result(payload, task, revision, record, created, reconciled, bound, comment_id=None):
        return {'id': task, 'kind': payload['kind'], 'revision': revision,
                'sha256': record['sha256'], 'acceptance_state': record['acceptance_state'],
                'created': created, 'reconciled': reconciled}

    def selectable(row, payload, operator, existing):
        records.require_typed(row, payload)
        if owner_records.state_ledger(row)[0] is not None:
            raise ValueError('A terminal requirement cannot be revised or reactivated; create a new requirement')

    values.update(validate=validate, build_record=build, check_acceptance=check_acceptance,
                  require_selectable=selectable,
                  acceptance_evidence=acceptance_evidence, before_evidence=before_evidence,
                  receipt_metadata=receipt_metadata,
                  read_receipt=read_owner_receipt,
                  live_acceptances=lambda row, operators: owner_records.existing_acceptances(row), result=result)
    return core.RecordSpec(**values)


def _payload(action, body, operation_id, run, task=None):
    """Deterministic content used by both application and receipt reconciliation."""
    payload = {'schema_version': 1, 'operation_id': operation_id,
               'operation': 'draft' if action == 'create' else 'revise',
               'acceptance_state': 'accepted' if action == 'accept' else 'draft'}
    if action == 'create':
        payload.update(body)
        if payload.get('kind') == 'requirement':
            payload.setdefault('key', 'req-' + content_hash({'operation_id': operation_id})[:12])
    else:
        identifier(task)
        row = records.find(records.read_rows(run), task)
        if row is None:
            raise ValueError('Requirement was not found')
        previous = records.existing_revisions(row).get(body['expected_revision'])
        if previous is None or previous['sha256'] != body['expected_sha256']:
            raise ValueError('Requirements changed. Reload and try again.')
        payload.update(task=task, kind='requirement' if 'key' in previous else 'brd-section',
                       title=body.get('title', previous['title']),
                       description=body.get('description', previous['description']),
                       revision=body['expected_revision'] + 1)
        if 'key' in previous:
            payload['key'] = previous['key']
    return payload


def apply(project_path, context, action, body, operation_id, run, task=None):
    """Called only by the effect-time checked owner adapter, holding project lock."""
    if (not isinstance(context, OwnerContext) or not owner_records.HUMAN.fullmatch(context.account_id)
            or governance.current(project_path, context.project) != context.governance
            or context.governance['mode'] != 'simple'):
        raise ValueError('Owner requirements context is stale or unavailable')
    body = checked_body(body, action)
    identifier(operation_id)
    if action in ('finish', 'abandon'):
        from requirement_terminal import recover
        return recover(project_path, context, action, task, body, run,
                       recovery_operation_id=operation_id)
    if action in ('withdraw', 'supersede'):
        from requirement_terminal import apply as apply_terminal
        return apply_terminal(project_path, context, action, body, operation_id, run, task)
    if task is not None:
        from requirement_terminal import pending_ids, require_unreserved_successor
        transition_rows = records.read_rows(run)
        require_unreserved_successor(project_path, context.project, task, transition_rows)
        pending, uncertain = pending_ids(project_path, context.project, transition_rows)
        if task in uncertain:
            raise ValueError(terminal.DAMAGED_RECEIPT)
        if task in pending:
            raise ValueError('Requirement transition is pending; finish or abandon it on the requirements page before editing')
    if action == 'governance':
        raise ValueError('Governance uses its separate owner action')
    if action == 'accept':
        row = records.find(records.read_rows(run), task)
        if row is not None and owner_records.state_ledger(row)[0] is not None:
            raise ValueError('A terminal requirement cannot be changed or reactivated; create a new requirement')
        revisions = records.existing_revisions(row) if row else {}
        latest = revisions.get(max(revisions)) if revisions else None
        if (latest and latest['revision'] == body['expected_revision']
                and latest['sha256'] == body['expected_sha256']
                and latest['acceptance_state'] == 'accepted'):
            evidence = owner_records.existing_acceptances(row).get(latest['revision'])
            if not records.resolved_acceptance(row, latest):
                raise ValueError('Requirement acceptance cannot be verified')
            if evidence:
                governance.validate_evidence(project_path, context.project, evidence)
            return {'id': task, 'kind': records.existing_kind(row), 'revision': latest['revision'],
                    'sha256': latest['sha256'], 'acceptance_state': 'accepted',
                    'created': False, 'reconciled': True}
    payload = _payload(action, body, operation_id, run, task)
    receipt = core.receipt_path(core.journal_dir(project_path, JOURNAL),
                                content_hash({'operation_id': operation_id}), 'requirement')
    prior = read_owner_receipt(receipt, missing=True)
    if prior and prior['status'] == 'released':
        raise ValueError('Failed creation was cleared. Start a new creation with a new operation ID.')
    if action == 'accept' and prior and prior['status'] == 'pending' and 'owner_decision' not in prior:
        raise ValueError('Pending requirement acceptance has no recorded decision binding; '
                         'Reload the requirement and press Accept again. '
                         'For a legacy interrupted acceptance, edit the draft and accept the new revision.')
    if task is not None:
        row = records.find(records.read_rows(run), task)
        for evidence in owner_records.existing_acceptances(row).values():
            governance.validate_evidence(project_path, context.project, evidence)
    return core.apply_native(payload, context.account_id, run, project_path,
                             _spec(context, body, action, operation_id, prior, run))


def web_action(root, project_path, project, request, authority_config, runner, guarded_write):
    """Keep receipt failure details inside every creation recovery route."""
    if request.get('args') == ['baseline']:
        from requirement_baseline_http import web_action as baseline_action
        return baseline_action(root, project_path, project, request, authority_config, runner, guarded_write)
    recovery = request.get('args') in (['recoveries'], ['release'])
    try:
        answer = _web_action(root, project_path, project, request, authority_config, runner, guarded_write)
    except (ValueError, OSError) as error:
        if not recovery:
            raise
        raise ValueError(recovery_error(error, RECOVERY_WRITE_ERROR)) from None
    if recovery and answer.get('returncode') and answer.get('stderr'):
        answer = dict(answer, stderr=recovery_error(answer['stderr'], RECOVERY_WRITE_ERROR))
    return answer


def _web_action(root, project_path, project, request, authority_config, runner, guarded_write):
    """Endpoint adapter; caller holds project lock, guarded_write holds authority lock."""
    from http_authority import OperationJournal, journal_path, operation_hash, principal_key, stamp_write
    # Stable account identity applies only to this checked owner adapter; keep
    # the actual session descriptor intact for every live authority recheck.
    account_hash = lambda built, trusted: operation_hash(built, trusted, account_identity=True)
    account_key = lambda built, trusted: principal_key(built, trusted, account_identity=True)
    from export_requirements import parse_json
    args = request.get('args')
    if args == ['recoveries']:
        def read_effect():
            context = owner_context(project_path, project, request, authority_config)
            return {'returncode': 0, 'stdout': json.dumps(recovery_projection(project_path, context, runner)) + '\n', 'stderr': ''}
        return guarded_write(root, request, journal_path(project_path), read_effect,
                             authority_config=authority_config, require_authority=True, runner=runner,
                             account_identity=True, identity_check=lambda: owner_context(
                                 project_path, project, request, authority_config))
    if (not isinstance(args, list) or not args or args[0] not in ('create', 'revise', 'accept', 'governance', 'release', 'withdraw', 'supersede', 'finish', 'abandon')
            or len(args) != (2 if args[0] in ('revise', 'accept', 'withdraw', 'supersede', 'finish', 'abandon') else 1)):
        raise ValueError('Unsupported owner requirements action')
    action = args[0]
    attachment = (request.get('attachments') or {}).get('payload')
    if not isinstance(attachment, dict) or not isinstance(attachment.get('text'), str):
        raise ValueError('Requirements action needs its attached content')
    body = checked_body(parse_json(attachment['text']), action)
    operation_id = request.get('operation_id')
    identifier(operation_id)
    # Service-only session shape and ordinary refusals precede reservation. The
    # membership check is repeated inside the effect under the authority lock.
    def editor_context():
        """The live editor for this action, or a refusal naming the rule.

        The governance-mode switch stays the OWNER's (owner decision 11(i) of
        kittrial-5bb.278): it changes the rules, not a requirement's text, so a
        coordinator - or an agent acting for one - is refused here as well as at the
        route, even if some other caller reached this adapter directly.
        """
        context = owner_context(project_path, project, request, authority_config,
                                simple=action != 'governance')
        if action == 'governance' and (context.role != 'owner' or context.agent_id is not None):
            raise ValueError('Switching requirements governance needs the signed-in project owner')
        return context
    editor_context()
    def identity_check():
        # Check current owner membership under the authority lock even when a
        # journal replay returns without calling the effect.
        return editor_context()

    def effect():
        context = editor_context()
        if action == 'governance':
            result = governance.set_mode(project_path, project, body.get('mode'), context.account_id,
                                         operation_id, body['expected_revision'], body['expected_sha256'])
            runner.wrote = True
        elif action == 'release':
            result = release_creation(project_path, context, body, runner, runner)
        else:
            result = apply(project_path, context, action, body, operation_id, runner,
                           task=args[1] if len(args) == 2 else None)
        return {'returncode': 0, 'stdout': json.dumps(result, ensure_ascii=False) + '\n', 'stderr': ''}
    journal = OperationJournal(journal_path(project_path))
    prior = journal.lookup(operation_id)
    answer = guarded_write(root, request, journal_path(project_path), effect,
                           authority_config=authority_config, require_authority=True, runner=runner,
                           account_identity=True, identity_check=identity_check)
    if (answer.get('returncode') != 124 or prior is None
            or prior.get('state') not in ('unknown', 'in_progress')
            or journal.expired(prior)
            or prior.get('principal') != account_key(request, True)
            or prior.get('request_hash') != account_hash(request, True)):
        return answer

    # A retry does not release or re-run the unknown outer operation. Reconcile
    # its EXACT inner receipt through a separate guarded recovery operation.
    # This preserves normal journal uncertainty everywhere else; no auth policy
    # or generic run_guarded retry rule changes. The caller holds the project lock.
    def reconcile():
        context = editor_context()
        entry = journal.lookup(operation_id)
        if (entry is None or entry.get('state') not in ('unknown', 'in_progress')
                or journal.expired(entry)
                or entry.get('principal') != account_key(request, True)
                or entry.get('request_hash') != account_hash(request, True)):
            raise ValueError('Requirements recovery identity changed; ask the project owner to reconcile it')
        if action == 'governance':
            stored = governance.snapshot(project_path, project).get(governance.FILE, {})
            match = next((e for e in stored.get('revisions', []) if e['operation_id'] == operation_id), None)
            if (match is None or match['actor'] != context.account_id
                    or match['mode'] != body.get('mode') or match['via'] != 'session'
                    or match['revision'] != body['expected_revision'] + 1
                    or match['previous_sha256'] != body['expected_sha256']):
                raise ValueError('No matching governance change was confirmed; keep the original operation unknown')
        elif action == 'release':
            pass  # release_creation revalidates the retained audit and original identity.
        elif action in ('finish', 'abandon'):
            pass  # Exact receipt and effect-time owner are checked by recover.
        elif action in ('withdraw', 'supersede'):
            from requirement_terminal import recoverable
            recoverable(project_path, context, action, args[1], body, operation_id)
        else:
            payload = _payload(action, body, operation_id, runner, args[1] if len(args) == 2 else None)
            path = core.receipt_path(core.journal_dir(project_path, JOURNAL),
                                     content_hash({'operation_id': operation_id}), 'requirement')
            if not path.is_file():
                raise ValueError('No matching requirement receipt was confirmed; keep the original operation unknown')
            receipt = read_owner_receipt(path)
            if (receipt.get('actor') != context.account_id
                    or receipt.get('sha256') != content_hash({'actor': context.account_id, 'payload': payload})
                    or receipt.get('status') not in ('pending', 'complete')):
                raise ValueError('Requirement recovery receipt does not match this exact owner request')
        completed = stamp_write(effect())  # exact native receipt, same time on future replay
        journal._actor = request['actor']; journal._route = request.get('route')
        journal.complete(operation_id, completed, account_hash(request, True), account_key(request, True))
        return completed

    recovery = dict(request, operation_id='owner-recover-' + content_hash({
        'original': operation_id, 'request_sha256': account_hash(request, True)})[:40],
        route='requirements-recovery')
    # An interrupted recovery remains unknown too. Never rerun that identity:
    # a later attempt gets its own deterministic successor and must again prove
    # the original inner receipt under the authority lock before any effect.
    seen = set()
    while recovery['operation_id'] not in seen:
        seen.add(recovery['operation_id'])
        interrupted = journal.lookup(recovery['operation_id'])
        if interrupted is None or interrupted.get('state') not in ('unknown', 'in_progress'):
            break
        if (journal.expired(interrupted) or interrupted.get('principal') != account_key(recovery, True)
                or interrupted.get('request_hash') != account_hash(recovery, True)):
            return answer  # preserve the conflicting or expired uncertainty
        recovery['operation_id'] = 'owner-recover-' + content_hash({
            'original': operation_id, 'previous': recovery['operation_id'],
            'request_sha256': account_hash(request, True)})[:40]
    else:
        return answer
    return guarded_write(root, recovery, journal_path(project_path), reconcile,
                         authority_config=authority_config, require_authority=True, runner=runner,
                         account_identity=True, identity_check=identity_check)


def room_decision(root, project_path, project, request, authority_config, runner, guarded_write):
    """The service-only ``room-decision`` action: one native decision from a room item.

    Live authority is re-checked inside the endpoint, under the authority lock, exactly as
    ``owner-requirements`` does (the coordinator's condition 1 on the plan): the descriptor
    must be a signed-in account's, the account must be the project's owner or coordinator
    *now*, and only then is the item read and the decision created.  Never a credential.
    The item's current title, text and evidence pointer are read from the room segment and
    compared with the request, so the decision cannot be made for a different item state.
    """
    from http_authority import file_lock, journal_path, read_state, requirement_editor
    from project_creation import service_descriptor
    import rooms
    args = request.get('args')
    if not isinstance(args, list) or len(args) != 1 or not isinstance(args[0], str):
        raise ValueError('Expected one room decision payload; nothing was written.')
    try:
        body = record_json.loads(args[0])
    except ValueError:
        raise ValueError('The room decision payload is not valid JSON; nothing was written.') from None
    # kittrial-5bb.673 step 3b: a decision item of a guest interview names its interview, not a room,
    # and its pointer is the confirmed summary's; it is read from the interview's folder.
    interview = isinstance(body, dict) and body.get('source') == 'interview'
    allowed = ({'schema_version', 'operation', 'source', 'interview_id', 'sequence', 'title', 'text',
                'evidence', 'operation_id'} if interview else
               {'schema_version', 'operation', 'room', 'sequence', 'title', 'text', 'evidence', 'operation_id'})
    if (not isinstance(body, dict) or set(body) != allowed or body.get('schema_version') != 1
            or body.get('operation') != 'issue'):
        raise ValueError('Unsupported room decision fields; nothing was written.')
    try:
        if interview:
            import interview_store
            interview_store.check_interview_id(body['interview_id'])
            rooms.check_evidence(body['evidence'], rooms.INTERVIEW_EVIDENCE)
        else:
            rooms.check_room_id(body['room'])
            rooms.check_evidence(body['evidence'])
        rooms.check_title(body['title'])
        rooms.check_item_text(body['text'], rooms.limits(root)['max_message_chars'])
    except rooms.Refusal as error:
        raise ValueError(str(error)) from None
    if type(body['sequence']) is not int or body['sequence'] < 1:
        raise ValueError('The room item number must be a positive whole number')
    operation_id = body['operation_id']
    identifier(operation_id)
    if request.get('operation_id') not in (None, operation_id):
        raise ValueError('The room decision operation id changed; nothing was written.')
    descriptor = service_descriptor(request, authority_config, 'room-decision')
    if descriptor.get('project') != project:
        raise ValueError('Room decisions need the signed-in owner or coordinator of this project')
    if descriptor.get('via') != 'session':
        raise ValueError('Room decisions need a signed-in person; an agent credential cannot decide an item')

    def authority():
        with file_lock(authority_config.lock):
            state = read_state(authority_config.store)
        editor = requirement_editor(state, project, descriptor)
        if editor.get('role') not in ('owner', 'coordinator'):
            raise ValueError('Only the project owner or a coordinator can decide a room decision item')
        if interview:
            # The interview's item, read as the route reads it: a closed interview with its completion
            # marker and a confirmed binding (G12), the item undecided and unchanged.
            try:
                item = interview_store.read_item_for_decision(project_path, body['interview_id'], body['sequence'])
            except rooms.Refusal as error:
                raise ValueError(str(error)) from None
            if (item['item_kind'] != 'decision' or item['state'] not in ('proposed', 'amended')
                    or item['title'] != body['title'] or item['text'] != body['text']
                    or item['evidence'] != body['evidence']):
                raise ValueError('The interview decision item changed; reload the interview and try again')
            return editor
        # Review b1 of kittrial-5bb.388: the archived-room refusal is enforced here as well
        # as in the HTTP route, so no caller of this service-only action can create a
        # decision from an item in a room that is already archived.
        room = rooms.read_room(project_path, body['room'])
        if room['state'] != 'open':
            raise ValueError('This room is archived; its items can be read, not decided.')
        item = rooms.read_item(project_path, body['room'], body['sequence'])
        if item['moderated'] or item['item_kind'] != 'decision' or \
                item['state'] not in ('proposed', 'amended'):
            raise ValueError('The room decision item changed; reload the room and try again')
        if (item['title'] != body['title'] or item['text'] != body['text']
                or item['evidence'] != body['evidence']):
            raise ValueError('The room decision item changed; reload the room and try again')
        return editor

    authority()

    def identity_check():
        return authority()

    def effect():
        authority()
        if interview:
            description = (rooms.guest_interview_source_line(body['evidence']) + '\n\n## Decision\n'
                           + body['text'] + '\n\n## Rationale\n'
                           'Accepted from a guest interview by the project owner or a coordinator.\n\n'
                           '## Alternatives Considered\nLeave it as an open item.\n\n' + body['evidence'] + '\n')
        else:
            description = ('## Decision\n' + body['text'] + '\n\n## Rationale\n'
                           'Accepted from a project room by the project owner or a coordinator.\n\n'
                           '## Alternatives Considered\nLeave it as an open item.\n\n'
                           + body['evidence'] + '\n')
        identity = content_hash({'room_decision': operation_id})
        decision_id = create_decision(runner, body['title'], description, identity)
        return {'returncode': 0,
                'stdout': json.dumps({'schema_version': 1, 'decision_id': decision_id,
                                      'evidence': body['evidence']}) + '\n',
                'stderr': ''}

    # Round 6 of kittrial-5bb.388 (b1): the journal row is bound to the ACCOUNT, as the owner
    # requirement writes are, not to the login session, so the same person's retry after
    # signing in again replays the recorded decision instead of being refused as a
    # different principal (and then cancelled into a second decision).
    return guarded_write(root, request, journal_path(project_path), effect,
                         authority_config=authority_config, require_authority=True,
                         runner=runner, identity_check=identity_check, account_identity=True)


def read(project_path, project, args, run, operators=None):
    """One read-only native snapshot; current content and exact historical refs."""
    if isinstance(args, list) and args[:1] in (['baselines'], ['baseline'], ['export'], ['changes']):
        from requirement_baseline_http import read as baseline_read
        return baseline_read(project_path, project, args, run, operators)
    if args == ['governance']:
        return governance.read_state(project_path, project)
    if args == ['snapshot']:
        return governance.snapshot(project_path, project)
    if not isinstance(args, list) or args[:1] not in (['list'], ['brd'], ['get']):
        raise ValueError('Use requirements list, get ID, governance or brd')
    if len(args) != (2 if args[0] == 'get' else 1):
        raise ValueError('Unexpected requirements read argument')
    labels = ['requirement', 'brd-section']
    # Requirements are native tasks carrying these labels. The pinned native
    # tracker has no requirement/brd-section issue types, so its unreadable-row
    # membership probes must use the supported label filters.
    rows = record_json.classify(records.read_rows(run), run, labels)
    return read_snapshot(project_path, project, args, rows, run, operators)


def is_requirement_row(row):
    """The served reader's row selection, shared by snapshot consumers."""
    labels = ['requirement', 'brd-section']
    return bool(records.TYPE_LABELS.intersection(row.get('labels') or [])
                or row.get('issue_type') in labels or record_json.selected(row, labels))


def read_snapshot(project_path, project, args, rows, run, operators=None, check_budget=None):
    """The existing requirement read projection over a caller's loaded snapshot.

    Receipt, governance, acceptance and recovery rules are shared with ``read``.
    ``run`` remains the own-kind reader's explicit native-read boundary.
    """
    if not isinstance(args, list) or args[:1] not in (['list'], ['brd'], ['get']):
        raise ValueError('Use requirements list, get ID or brd')
    if len(args) != (2 if args[0] == 'get' else 1):
        raise ValueError('Unexpected requirements read argument')
    from requirement_terminal import projection, scan
    receipts, damaged = scan(project_path, project)
    items, decisions = validated_items(project_path, project, rows, operators, receipts, damaged,
                                       check_budget=check_budget)
    for item in items:
        item['supersedes'] = [dict(id=old['id'], revision=old['state']['revision'],
                                  sha256=old['state']['record_sha256']) for old in items
                             if old.get('requirement_state') == 'superseded'
                             and old['state']['superseded_by']['id'] == item['id']]
    recoveries = projection(project_path, project, rows, run, receipts=receipts, damaged=damaged)
    for item in items:
        item['pending_transition'] = next((r for r in recoveries['items'] if r['id'] == item['id']), None)
        item['completion'] = recoveries['completions'].get(item['id'])
    if args[0] == 'get':
        found = next((item for item in items if item['id'] == args[1]), None)
        if found is None:
            raise ValueError('Requirement was not found')
        if found.get('unreadable'):
            raise ValueError(found['message'])
        return found
    result = {'project': project, 'governance': governance.read_state(project_path, project),
              'items': items, 'total': len(items),
              'nonterminal_ids': [item['id'] for item in items if item.get('requirement_state') == 'active'],
              'terminal_recoveries': recoveries,
              'jobs': [{'id': row['id'], 'title': row.get('title', '')}
                       for row in rows if row.get('issue_type') in ('epic', 'job', 'task')
                       and not records.TYPE_LABELS.intersection(row.get('labels') or [])
                       and 'gt:slot' not in (row.get('labels') or [])
                       and not row.get('malformed')]}
    if args[0] == 'brd':
        result['decisions'] = decisions
    return result


def validated_items(project_path, project, rows, operators, receipts, damaged, check_budget=None):
    """Validate requirement content and state from a caller's native snapshot.

    Recovery actions and their native absence probes belong to the full
    requirements page. This projection needs only the supplied export and
    the project-local evidence.
    """
    pending, pending_error = terminal.pending_ids(project_path, project, rows, receipts=receipts, damaged=damaged)
    items, decisions = [], []
    for row in rows:
        if check_budget is not None:
            check_budget()
        if not is_requirement_row(row):
            continue
        try:
            if row.get('malformed'):
                raise ValueError('native row is unreadable')
            kind = records.existing_kind(row)
            revisions = records.existing_revisions(row)
            for evidence in owner_records.existing_acceptances(row).values():
                governance.validate_evidence(project_path, project, evidence)
            if not revisions:
                raise ValueError('content was not confirmed; retry the original creation request')
            history, accepted_history = [], []
            for number in sorted(revisions):
                record = revisions[number]
                accepted = records.resolved_acceptance(row, record, operators)
                if record['acceptance_state'] == 'accepted' and not accepted:
                    raise ValueError('acceptance cannot be verified')
                history.append(dict(record))
                if accepted:
                    accepted_history.append(dict(record))
            evidence = records.existing_acceptances(row, operators)
            latest = history[-1]
            accepted = accepted_history[-1] if accepted_history else None
            state, reason, status, state_error = None, None, 'active', None
            try:
                state, reason = owner_records.state_ledger(row)
                if state is not None:
                    governance.validate_evidence(project_path, project, state)
                    status = state['state']
                if row['id'] in pending_error:
                    raise ValueError(terminal.DAMAGED_RECEIPT)
                if row['id'] in pending:
                    raise ValueError('Requirement transition is pending; finish or abandon it on the requirements page')
            except (ValueError, TypeError, KeyError):
                # A late native decision that no longer binds the latest revision
                # is still the decision; once its receipt is resolved (or while
                # it is not the pending one) the requirement reads terminal.
                # An ambiguous, incomplete or still-pending pair stays unknown
                # and points at its recovery command.
                state = reason = None
                if row['id'] not in pending and row['id'] not in pending_error:
                    try:
                        landed = owner_records.landed_pair(row)
                        if landed is not None:
                            governance.validate_evidence(project_path, project, landed[0])
                            state, reason = landed
                            status = state['state']
                    except (ValueError, TypeError, KeyError):
                        state = reason = None
                if state is None:
                    # A later decision on this requirement has completed: the late
                    # state of an earlier abandoned decision is superseded, so the
                    # requirement reads the later decision's status rather than
                    # staying unknown behind a command that can no longer be run.
                    try:
                        superseded = terminal.superseded_late_state(row, receipts)
                        if superseded is not None:
                            governance.validate_evidence(project_path, project, superseded['owner_state'])
                    except (ValueError, TypeError, KeyError):
                        superseded = None
                    if superseded is not None:
                        state = superseded['owner_state']
                        reason = (owner_records.landed_reason(row, state)
                                  or superseded['owner_state_reason'])
                        status = state['state']
                if state is None:
                    status = 'unknown'
                    state_error = (terminal.DAMAGED_RECEIPT if row['id'] in pending_error
                                   else 'Requirement transition is pending; finish or abandon it on the requirements page' if row['id'] in pending
                                   else 'Requirement status cannot be verified; ask the project owner to reconcile it')
                    if (row['id'] not in pending and row['id'] not in pending_error
                            and 'admin.py requirement-reconcile' not in state_error):
                        states, _ = owner_records.recorded_states(row)
                        if len(states) == 1:
                            state_error = ('Requirement terminal evidence needs reconciliation; the host operator runs '
                                           'admin.py requirement-reconcile --operation-id %s'
                                           % next(iter(states.values()))['operation_id'])
            pending_draft = latest if latest['acceptance_state'] == 'draft' else None
            items.append({'id': row['id'], 'kind': kind, 'current': latest,
                          'accepted': accepted, 'pending_draft': pending_draft,
                          'pending_author': pending_revision_author(row, pending_draft) if pending_draft else None,
                          'history': history, 'acceptance': evidence.get(accepted['revision']) if accepted else None,
                          'requirement_state': status, 'state': state, 'reason': reason,
                          'state_message': state_error, 'state_history': [state] if state else []})
            for record in accepted_history:
                proof = evidence.get(record['revision'])
                if proof is not None:
                    decisions.append({'id': proof['decision']['decision_id'], 'requirement_id': row['id'],
                                      'title': 'Accepted ' + record['title'], 'revision': record['revision']})
        except (ValueError, TypeError, KeyError):
            # The affected row stays visible by proved id. Never promote a bad
            # acceptance, infer text from mutable fields, or hide healthy rows.
            items.append({'id': row['id'], 'kind': 'unreadable', 'unreadable': True,
                          'message': 'Requirement %s cannot be read or its acceptance cannot be verified; ask the project owner to reconcile it' % row['id'],
                          'current': None, 'accepted': None, 'pending_draft': None, 'history': []})
    items.sort(key=lambda item: (item['kind'], (item['current'] or {}).get('key', ''), item['id']))
    return items, decisions


def pending_revision_author(row, record):
    """Exact revision attribution; ordinary endpoint labels are not verified names."""
    from reserved_comments import parse_requirement_record
    authors = set()
    for comment in row.get('comments') or []:
        body = comment.get('text')
        if not isinstance(body, str) or not body.startswith(records.REVISION_PREFIX):
            continue
        if parse_requirement_record(body) != record:
            continue
        author = comment.get('author')
        if not isinstance(author, str) or not author.strip() or '\0' in author:
            return None
        at = comment.get('created_at')
        try:
            if not isinstance(at, str) or len(at) > 80:
                raise ValueError('No usable revision time')
            parsed = datetime.fromisoformat(at.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                raise ValueError('Revision time has no timezone')
        except ValueError:
            at = None
        authors.add((author, at))
    if len(authors) != 1:
        return None
    author, at = next(iter(authors))
    # Exact HTTP account IDs require live authority on every endpoint action
    # (http_actor_denial). Near matches remain ordinary caller-supplied labels.
    kind = 'account' if owner_records.HUMAN.fullmatch(author) else 'contributor-name'
    return {'kind': kind, 'text': author[:200],
            'omitted_chars': max(0, len(author) - 200), 'at': at}
