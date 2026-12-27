"""Web merge-slot effects. The caller holds project and live-authority locks.

Native slot state, the existing context and guarded receipts remain authoritative.
The ordinary host coordination operations keep their payloads and answers.
"""
from pathlib import Path

import coordination
import record_json
from requirements import _unique_object, canonical_bytes


def _read_context(path):
    from admin import read_regular_text
    value = record_json.loads(read_regular_text(path), object_pairs_hook=_unique_object)
    canonical_bytes(value)
    return value


class SlotError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


FIELDS = {'check': set(), 'acquire': {'task', 'target'}, 'release': set(),
          'force-release': {'expected_holder', 'reason'}, 'create': set(),
          # kittrial-5bb.750: the merge gate's read-only replay check, and the project
          # setting's web setter (a session project.admin only).
          'gate-check': {'task'}, 'gate-set': {'premerge_requires_head'}}
#: Fields an operation may carry beyond FIELDS. A force-release names the task the page saw
#: held (kittrial-5bb.268 item 4): a holder who released and took the slot again for another
#: task is a different acquisition, and a stale page must not release it. Optional so an
#: older named client (holder only) keeps working with the holder-only comparison.
#: An acquire may name the head being merged (kittrial-5bb.750), and so may its gate-check.
#: A gate-check that names the ``target`` too asks, after the gate, whether the caller holds the slot
#: for exactly this acquire now (kittrial-eu96).
OPTIONAL = {'force-release': {'expected_task'}, 'acquire': {'head'}, 'gate-check': {'head', 'target'}}
#: The context keys: the legacy shape, and the extended shape with an optional head.
CONTEXT_KEYS = {'holder', 'task', 'target'}


def validate(payload):
    if not isinstance(payload, dict) or payload.get('operation') not in FIELDS:
        raise SlotError(422, 'Supply a merge-slot operation')
    operation = payload['operation']
    extra = set(payload) - FIELDS[operation] - {'operation'}
    if not FIELDS[operation] | {'operation'} <= set(payload) or not extra <= OPTIONAL.get(operation, set()):
        raise SlotError(422, 'Invalid fields for merge-slot ' + operation)
    if operation in ('acquire', 'gate-check'):
        if not isinstance(payload['task'], str) or len(payload['task']) > 96:
            raise SlotError(422, 'Supply a short native task id')
        try:
            coordination.identifier(payload['task'])
        except ValueError:
            raise SlotError(422, 'Supply a short native task id') from None
        if 'head' in payload:
            import merge_gate
            try:
                merge_gate.check_head(payload['head'])
            except ValueError as error:
                raise SlotError(422, str(error)) from None
    if 'target' in payload:
        text(payload['target'], 'target', 160)
        plain(payload['target'], 'target')
    if operation == 'gate-set' and type(payload['premerge_requires_head']) is not bool:
        raise SlotError(422, 'premerge_requires_head must be true or false')
    if operation == 'force-release':
        text(payload['expected_holder'], 'expected_holder', 96)
        text(payload['reason'], 'reason', 1000)
        plain(payload['reason'], 'reason')
        if 'expected_task' in payload:
            if not isinstance(payload['expected_task'], str) or len(payload['expected_task']) > 96:
                raise SlotError(422, 'expected_task must be a short native task id')
            try:
                coordination.identifier(payload['expected_task'])
            except ValueError:
                raise SlotError(422, 'expected_task must be a short native task id') from None
    return operation


def text(value, field, bound):
    if not isinstance(value, str) or not value.strip() or len(value) > bound or '\0' in value:
        raise SlotError(422, field + ' must be nonblank text of at most ' + str(bound) + ' characters')


def plain(value, field):
    """The kit's plain-text rule for text other people read (kittrial-5bb.268 item 7).

    The target is shown on the page and in the context file; the reason goes into the web
    audit. Like the service's other reason fields (allow_actor_reason), they refuse control,
    bidi, zero-width, C1, tag and variation-selector characters; tab, newline and carriage
    return stay allowed. The expected holder is not checked here: it must equal the holder
    bd reports, whatever that holds.
    """
    from review_workflow import plain_text
    try:
        plain_text(value, field)
    except ValueError as error:
        raise SlotError(422, str(error)) from None


def snapshot(run, project, *, repair=False):
    """The slot as the page sees it: bd's check, the slot row and the context file.

    The endpoint calls this with the project's `.coordination.lock` held for a read too
    (about 1.1 s on real bd: two bd calls). That is deliberate (kittrial-5bb.268 item 6): the
    holder comes from bd's check and the task from `.merge-context.json`, which an acquire
    writes BEFORE bd takes the slot (coordination.apply_native). Read without the lock, a page
    could pair one acquisition's holder with another's task, and item 4's force-release
    comparison would then accept or refuse the wrong acquisition. The lock lives in
    endpoint.py, which this change leaves alone.
    """
    try:
        state = record_json.loads(run(['merge-slot', 'check', '--json']))
    except (ValueError, OSError):
        raise SlotError(503, 'The native merge slot cannot be read; ask an installation operator to inspect it.') from None
    if not isinstance(state, dict):
        raise SlotError(503, 'The native merge slot returned an unreadable state.')
    missing = coordination.merge_slot_missing(state)
    damaged = not missing and coordination.merge_slot_damaged(state)
    if not missing and (not isinstance(state.get('available'), bool)
                        or (state.get('holder') is not None and
                            (not isinstance(state['holder'], str) or len(state['holder']) > 96))):
        raise SlotError(503, 'The native merge-slot state is invalid; ask an installation operator to inspect it.')
    if not missing:
        # The row bd's own check answered for, not one named after the project folder
        # (kittrial-5bb.463). bd names the slot from the tracker's issue prefix, and a project
        # restored under a new name (`admin.py restore-new SOURCE NEW`) keeps the SOURCE's
        # prefix and its slot `SOURCE-merge-slot`. Naming `NEW-merge-slot` here made every
        # read of a healthy slot on such a project 503: the merge-slot page, and every
        # coordinator assign, which reads the slot before it judges the row. An id bd answered
        # that is not a slot id is refused. An answer without an id keeps the folder name,
        # exactly as before this change and unvalidated, as it always was: the kit built it, bd
        # did not say it (r2: validating it refused the one-letter projects of the test stand-ins).
        from reserved_comments import is_merge_slot_id
        if 'id' in state:
            slot_id = state['id']
            if not is_merge_slot_id(slot_id):
                raise SlotError(503, 'The native merge-slot state is invalid; ask an installation operator to inspect it.')
        else:
            slot_id = Path(project).name + coordination.MERGE_SLOT_SUFFIX
        try:
            rows = record_json.loads(run(['show', slot_id, '--json']))
            row = rows[0] if isinstance(rows, list) and len(rows) == 1 else rows
        except (ValueError, OSError):
            raise SlotError(503, 'The native merge-slot row cannot be read; ask an installation operator to inspect it.') from None
        if not isinstance(row, dict) or row.get('id') != slot_id:
            raise SlotError(503, 'The native merge-slot row is unreadable; ask an installation operator to inspect it.')
        # bd's check can still name a holder when someone closed the row, removed
        # its label or assigned it. These disagreeing native shapes need repair.
        wanted = 'in_progress' if state.get('holder') else 'open'
        damaged = damaged or row.get('status') != wanted or bool(row.get('assignee')) \
                  or coordination.MERGE_SLOT_LABEL not in (row.get('labels') or [])
    if (missing or damaged) and not repair:
        raise SlotError(503, 'The merge slot is ' + ('missing' if missing else 'damaged')
                        + '. A signed-in owner or superuser must use the explicit create/repair action.')
    result = {'available': bool(state.get('available')), 'holder': state.get('holder'),
              'context': None, 'missing': missing, 'damaged': damaged}
    if missing:
        return result
    context = _checked_context(project)
    if context and context['holder'] == result['holder']:
        # An older host accepts an unbounded target. Show it with explicit omission,
        # without altering the saved context or weakening same-context acquisition.
        result['context'] = dict(holder=context['holder'], task=context['task'], target=context['target'][:160])
        if len(context['target']) > 160:
            result['context']['target_omitted_chars'] = len(context['target']) - 160
        if 'head' in context:
            result['context']['head'] = context['head']
    return result


#: Said to a repeated acquire when nobody holds the slot any more (kittrial-eu96); %s names the key.
NOT_HELD = ('You no longer hold the merge slot: nobody holds it now. To acquire it again, send a new acquire '
            'with a new %s.')


def other_holder(run, project, actor, task, target, head, key='Idempotency-Key'):
    """Before a stored acquire answer goes out again: who else holds the slot now, or ``None`` (kittrial-eu96).

    The stored answer says "yours" as of the first acquire. ``None`` means that ``actor`` holds the slot at this
    moment for this ``task``, ``target`` and ``head`` (lowercase, or ``None``), and only then may that answer go
    out. They are compared as a new acquire compares them (``coordination.context_identity``): the slot can have
    been given back and taken anew for something else. Held by the actor for something else, or with no context
    recorded, is the refusal a new acquire gets; a slot that nobody holds has a sentence of its own; a slot or
    context that cannot be read is an error, never a holder. The caller holds the project lock and has judged the
    merge gate already: a repeat that the gate refuses reads no slot (kittrial-5bb.750, D01).
    """
    slot = snapshot(run, project)
    holder = slot['holder']
    if slot['available'] != (holder is None):
        raise SlotError(503, 'The native merge-slot state is inconsistent; ask an installation operator to inspect it.')
    if holder is None:
        raise SlotError(409, NOT_HELD % key)
    if holder != actor:
        return holder
    context = slot['context'] or {}
    if 'target_omitted_chars' in context:                       # shown cut; compared whole
        context = _checked_context(project) or {}
    if coordination.context_identity(context) != (actor, task, target, head):
        raise SlotError(409, coordination.HELD_DIFFERENTLY)
    return None


def _checked_context(project):
    """The project's recorded context, or ``None`` when there is none; one that cannot be read is a 503."""
    path = Path(project) / '.merge-context.json'
    try:
        context = _read_context(path) if path.exists() else None
    except (ValueError, OSError):
        raise SlotError(503, 'Merge-slot context cannot be read; an installation operator must inspect it before retrying.') from None
    if context is not None and not valid_context(context):
        raise SlotError(503, 'Merge-slot context has an invalid shape; an installation operator must inspect it before retrying.')
    return context


def valid_context(context):
    """The legacy ``{holder, task, target}`` context, or the extended one with a lowercase head.

    kittrial-5bb.750: a head acquire writes ``head`` (lowercase, 40 or 64 hex digits).
    Any other key, an ``override`` key included, or a bad type still answers 503.
    """
    if not isinstance(context, dict) or not CONTEXT_KEYS <= set(context) <= CONTEXT_KEYS | {'head'}:
        return False
    if any(not isinstance(context[k], str) for k in CONTEXT_KEYS):
        return False
    if 'head' in context:
        import merge_gate
        head = context['head']
        if not isinstance(head, str) or head != head.lower() or merge_gate.HEAD_PATTERN.fullmatch(head) is None:
            return False
    return True


def apply(payload, actor, run, project, operation_id, *, operators=None,
          coordinator_writes=False, independent_approval=False, owners=None, review_writes=False,
          decision=None):
    """One merge-slot operation; the caller holds the project and live-authority locks.

    ``decision`` (kittrial-5bb.750) is the merge-gate decision the endpoint made for an
    acquire under the same lock. With none, :func:`merge_gate.decide` runs here, before
    the slot is read, judging this call's own arguments: a missing slot or a damaged
    context can never mask the approval refusal. A ``CoordinatorRuleRefusal`` reaches the
    caller as that class; a plain ``ValueError`` of the native call is ``SlotError(409)``.
    """
    operation = validate(payload)
    if operation == 'gate-check':
        raise SlotError(422, 'gate-check is answered by the endpoint, never applied')
    if operation == 'gate-set':
        import merge_gate
        result = merge_gate.write(project, payload['premerge_requires_head'], actor, 'web')
        return {'operation': operation, 'operation_id': operation_id, 'actor': actor, 'setting': result,
                'premerge_requires_head': result['premerge_requires_head'],
                'old_value': result['old_value'], 'previous_trimmed': result['previous_trimmed'],
                **({'warning': result['warning']} if result.get('warning') else {})}
    if operation == 'acquire' and decision is None:
        import merge_gate
        decision = merge_gate.decide(dict(payload, operation='merge-acquire'), actor, run, project,
                                     inputs=merge_gate.GateInputs(coordinator_writes, independent_approval,
                                                                  operators, owners),
                                     verified_web_authority=True)
    before = snapshot(run, project, repair=operation == 'create')
    if operation == 'check':
        import merge_gate
        setting = merge_gate.settings(project)
        before = dict(before, premerge_requires_head=setting['premerge_requires_head'],
                      premerge_requires_head_source=setting['source'])
        if setting.get('warning'):
            before['premerge_requires_head_warning'] = setting['warning']
        return before
    if operation == 'force-release':
        # The project lock remains held across the comparison and bd's own atomic
        # holder comparison. A stale page cannot release the next holder's slot.
        if before['available'] or before['holder'] != payload['expected_holder']:
            raise SlotError(409, 'The merge-slot holder changed; read it again before forcing a release.')
        if 'expected_task' in payload and (before['context'] or {}).get('task') != payload['expected_task']:
            raise SlotError(409, 'The merge slot is now held for another task; read it again before forcing a release.')
        native = record_json.loads(run(['merge-slot', 'release', '--holder', payload['expected_holder'], '--json']))
    else:
        command = {'operation': 'merge-' + operation}
        if operation == 'acquire':
            command.update(task=payload['task'], target=payload['target'])
            if 'head' in payload:
                command['head'] = payload['head']
            rows = record_json.loads(run(['show', payload['task'], '--json']))
            row = rows[0] if isinstance(rows, list) and len(rows) == 1 else rows
            from reserved_comments import is_record_anchor
            if not isinstance(row, dict) or coordination.is_merge_slot(row) or is_record_anchor(row):
                raise SlotError(422, 'The merge-slot task must be one ordinary native task')
        from review_workflow import CoordinatorRuleRefusal
        try:
            native = coordination.apply_native(command, actor, run, project, operators=operators,
                                               coordinator_writes=coordinator_writes,
                                               independent_approval=independent_approval,
                                               owners=owners, verified_web_authority=True,
                                               review_writes=review_writes,
                                               **({'decision': decision} if operation == 'acquire' else {}))
        except CoordinatorRuleRefusal:
            # Keep the rule type for the endpoint marker and full HTTP sentence.
            raise
        except ValueError as error:
            raise SlotError(409, str(error)) from None
        if operation == 'acquire' and native.get('acquired') is not True:
            raise SlotError(409, 'The merge slot is held by ' + str(native.get('holder')))
    after = snapshot(run, project)
    return {'slot': after, 'operation': operation, 'operation_id': operation_id, 'actor': actor,
            'task_id': payload.get('task') or (before['context'] or {}).get('task'),
            'holder_before': before['holder'], 'holder_after': after['holder'],
            'reason': payload.get('reason'), 'result': native,
            # kittrial-5bb.750: the head the acquire was judged on (lowercase), or null.
            **({'head': decision.head} if operation == 'acquire' else {})}
