"""Strict web adapter over the unchanged native lifecycle payload.

The endpoint holds the project and configured authority locks. Its authority
callback verifies live coordinate permission; request data cannot supply it.
"""
import re

import lifecycle
import web_lifecycle_marks as marks
from requirements import content_hash


class LifecycleError(ValueError):
    def __init__(self, status, message, refused=None):
        super().__init__(message)
        self.status = status
        self.refused = refused           # the refusal's type, where a caller acts on it (kittrial-2lqz)


class LifecycleUncertain(RuntimeError):
    """A native event exists but its required host mark is not confirmed."""


FIELDS = {'read': {'task'},
          # The read-only merge check (kittrial-5bb.374). It takes no authority beyond
          # project read and writes nothing.
          'check': {'task'},
          'scope': {'task', 'scope', 'expected_scope_token', 'evidence', 'provenance'},
          'fact': {'task', 'dimension', 'value', 'scope', 'evidence', 'provenance'}}
OPTIONAL = {'check': {'target'}, 'scope': {'note'}, 'fact': {'note', 'trigger', 'run_evidence'}}

#: The honest rows for what the server cannot see. They are never a pass.
UNCHECKED = (
    dict(check='base_membership', known=False, reason='the server has no code-host access'),
    dict(check='tests', known=False, reason='the server has no code-host access'),
    dict(check='pushed_result', known=False, reason='the server has no code-host access'),
)


def validate(body, actor=None, operation_id=None):
    if not isinstance(body, dict) or not isinstance(body.get('operation'), str):
        raise LifecycleError(422, 'Supply a lifecycle operation')
    operation = body['operation']
    required = FIELDS.get(operation)
    if (required is None or not required | {'operation'} <= set(body)
            or set(body) - required - {'operation'} - OPTIONAL.get(operation, set())):
        raise LifecycleError(422, 'Invalid fields for lifecycle ' + operation)
    if (not isinstance(body['task'], str) or len(body['task']) > 96
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', body['task'])):
        raise LifecycleError(422, 'Supply a short native task id')
    if operation == 'check':
        if 'target' in body:
            # The same branch-name rule the merge-slot acquire writes.
            from web_merge_slot import SlotError, plain as plain_text, text as bounded_text
            try:
                bounded_text(body['target'], 'target', 160)
                plain_text(body['target'], 'target')
            except SlotError as error:
                raise LifecycleError(422, str(error)) from None
        return operation, None
    if operation == 'read':
        return operation, None
    if not isinstance(operation_id, str) or not lifecycle.LABEL.fullmatch(operation_id):
        raise LifecycleError(422, 'A stable operation identity is required for a lifecycle write')
    if operation == 'scope':
        token = body['expected_scope_token']
        if token is not None and (not isinstance(token, str) or not re.fullmatch('[a-f0-9]{64}', token)):
            raise LifecycleError(422, 'expected_scope_token must be the current token or null')
    elif body['dimension'] not in lifecycle.DIMENSIONS:
        raise LifecycleError(422, 'The web route writes only the six lifecycle facts')
    try:
        native = dict(schema_version=1, operation_id=operation_id, task=body['task'],
                      actor=actor, dimension='lifecycle-scope' if operation == 'scope' else body['dimension'],
                      value=content_hash(body['scope']) if operation == 'scope' else body['value'],
                      scope=body['scope'], evidence=body['evidence'], provenance=body['provenance'])
        for key in OPTIONAL.get(operation, ()):
            if key in body:
                native[key] = body[key]
        lifecycle.validate_payload(native)
        lifecycle.run_evidence.check_fact_fields(native)
        # Native compatibility permits historical pointer lists. Bound new HTTP
        # inputs here without changing how those old events validate or read.
        if len(native['evidence']) > 50:
            raise ValueError('At most 50 evidence pointers may be supplied')
        for pointer in native['evidence']:
            lifecycle.one_line(pointer, 'evidence pointer', 2000)
    except (ValueError, TypeError, KeyError) as error:
        raise LifecycleError(422, str(error)) from None
    return operation, native


def task_state(rows, task):
    issue = next((r for r in rows if r.get('id') == task and r.get('issue_type') != 'event'), None)
    if issue is None:
        raise LifecycleError(404, 'Lifecycle task does not exist')
    if issue.get('malformed'):
        raise LifecycleError(503, 'Lifecycle task cannot be read; an operator repairs its native row')
    from coordination import is_merge_slot
    from reserved_comments import is_record_anchor
    if is_merge_slot(issue) or is_record_anchor(issue):
        raise LifecycleError(422, 'The lifecycle route requires an ordinary native task')
    state = next((s for s in lifecycle.project_facts(rows) if s['id'] == task), None)
    if state is None:
        raise LifecycleError(503, 'Lifecycle state cannot be read')
    return issue, state


def review_state(issue, operators=None, project=None):
    import review_workflow as review
    ordered, voids, invalid, refused, positions, reverts, bad_reverts = review.history(issue, operators, project)
    state = review.projection(ordered, voids, invalid, refused, positions, reverts, bad_reverts,
                              closed=issue.get('status') == 'closed')
    return ordered, state


def standing_approval(issue, operators=None, owners=None, project=None):
    """The writer's approval-only check: a current independent approval.

    The source and party checks are separate so :func:`approved_source` can keep
    main's refusal order: approval, source commit, parties-callable, then party
    (kittrial-5bb.374 review item b1). The read-only integration check calls the
    halves because it reports each check as its own row.
    """
    import review_workflow as review
    try:
        ownership = review.owner_map(owners)
    except (ValueError, OSError):
        raise LifecycleError(503, 'Ownership cannot be read; an operator repairs the session registry') from None
    ordered, state = review_state(issue, operators, project)
    contribution = state.get('contribution') or {}
    allowed, reason = review.independent_approval_state(issue, operators, ownership, project)
    if not allowed:
        raise LifecycleError(409, 'A current independent approval is required: ' + str(reason))
    entry = review.approving_entry(ordered, contribution['comment_id'])
    approver = entry[1].get('author') if entry else None
    return dict(id=contribution['comment_id'], commit=contribution.get('commit'),
                author=contribution.get('author'), approver=approver, standing=True)


def source_matches(scope, approved):
    """The writer's source check, with the sentence every writer already uses."""
    commit = (approved or {}).get('commit')
    if (not isinstance(commit, str) or not lifecycle.COMMIT.fullmatch(commit)
            or scope is None or scope.get('source_commit') != commit):
        raise LifecycleError(409, 'The full source commit must match the current approved contribution')
    return commit


#: The one sentence (409) for an approval of the author's or the current assignee's party.
OTHER_PARTY_REQUIRED = 'The approval must be from another party than the author and current assignee'


def approved_party(approved, issue, parties=None, by_agent=None):
    """The writer's authenticated party checks, after approval and source.

    Main's order matters when two checks fail at once: the source sentence and
    its 409 win over the missing-party 503 and the same-party 409.

    ``by_agent(approver, author, assignee)`` (kittrial-5bb.560) is the project's
    by-agent approval decision (:func:`http_authority.by_agent_approval`, from the
    present state). It is asked only when the party sets meet, and lets the approval
    through only when its answer is ``allowed``: a coordinator agent that approved
    ANOTHER agent of its person, or a worker credential only that person held, while
    the project's setting is ``by-agent`` and its grant is effective now. Without it
    the rule is the strict one, exactly as before.
    """
    if not callable(parties):
        raise LifecycleError(503, 'Configured web party ownership is unavailable')
    approver = (approved or {}).get('approver')
    author = (approved or {}).get('author')
    assignee = issue.get('assignee')
    approving_party = parties(approver)
    if not approving_party:
        raise LifecycleError(409, OTHER_PARTY_REQUIRED)
    if (approving_party & parties(author)) or (assignee and approving_party & parties(assignee)):
        decision = by_agent(approver, author, assignee) if callable(by_agent) else None
        if getattr(decision, 'allowed', False) is not True:
            raise LifecycleError(409, OTHER_PARTY_REQUIRED)
    return sorted(approving_party)


def approved_source(issue, scope, operators=None, owners=None, project=None, parties=None, by_agent=None):
    """Approval, full source commit, parties callable, other party: main's order."""
    approved = standing_approval(issue, operators, owners, project)
    approved['commit'] = source_matches(scope, approved)
    approved_party(approved, issue, parties, by_agent)
    return approved


def held_slot(run, project, actor, task):
    from web_merge_slot import snapshot, SlotError
    try:
        slot = snapshot(run, project)
    except SlotError as error:
        raise LifecycleError(error.status, str(error)) from None
    if slot.get('holder') != actor or (slot.get('context') or {}).get('task') != task:
        raise LifecycleError(409, 'Hold the merge slot for this task before recording reviewed or integrated facts')
    return slot


def mark_admission(project, enabled, event_id=None):
    journal = marks.read_journal(project)
    if journal['invalid']:
        raise LifecycleError(503, 'Web lifecycle mark family needs operator repair')
    if event_id is not None and event_id in journal['entries']:
        return journal
    if enabled is not True:
        raise LifecycleError(503, 'Web lifecycle mark writer is OFF; an installation operator enables '
                             'web_lifecycle_mark_writes after restore readiness')
    # A complete maximum-sized entry must fit before any native effect.
    if (len(journal['entries']) >= marks.MAX_RECORDS
            or journal['bytes'] + marks.MAX_RECORD_BYTES > marks.MAX_FAMILY_BYTES):
        raise LifecycleError(503, 'Web lifecycle mark family is full; an operator reconciles its capacity')
    return journal


def read(task, actor, run, project, *, coordinate=False, mark_writes=False,
         operators=None, owners=None, parties=None, by_agent=None):
    from briefing import _direct_task_rows
    from pathlib import Path
    path = Path(project)
    selected = _direct_task_rows(path.parent.parent, path.name, task, catalogs=False)
    rows = lifecycle.read_event_rows(run, rows=selected)
    issue, state = task_state(rows, task)
    scope = state['scope']
    # kittrial-5bb.297, fail closed and still readable: a review chain that exists but
    # cannot be parsed may carry a hold this read cannot see, so the page ANSWERS with
    # that reason (in every affordance and hold refusal below) instead of erroring -
    # an operator reading the page is how the chain gets repaired.
    try:
        _, review = review_state(issue, operators, project)
    except ValueError as error:
        review = None
        unreadable = ('the review chain of this task cannot be read (%s), so a hold it may '
                      'carry cannot be seen; an operator repairs the chain (voids reconcile '
                      'it), and until then no fact and no integration is allowed'
                      % str(error)[:120])
    facts = {dimension: dict(fact) for dimension, fact in state['facts'].items()}
    events = {row.get('id'): row for row in rows if isinstance(row, dict) and row.get('issue_type') == 'event'}
    for dimension, fact in facts.items():
        payload = (lifecycle.native_event(events.get(fact.get('event_id'))) or {}).get('payload')
        if (payload is not None and payload['scope'] == scope and payload['dimension'] == dimension
                and payload['value'] == fact['value']):
            # The current native evidence is the source of optional read details;
            # an older scope, ambiguous event or legacy row supplies none.
            fact.update({field: payload[field] for field in ('note', 'trigger') if field in payload})
    approval = None
    reason = None
    try:
        approval = approved_source(issue, scope, operators, owners, project, parties, by_agent)
        held_slot(run, project, actor, task)
    except LifecycleError as error:
        reason = str(error)
    except ValueError as error:
        # kittrial-5bb.297: the standing-approval read shares the review chain; an
        # unreadable chain is the same fail-closed reason, not a failed page.
        reason = unreadable if review is None else str(error)
    mark_reason = None
    try:
        mark_admission(project, mark_writes)
    except LifecycleError as error:
        mark_reason = str(error)
    hold_refusals = {}
    for dimension in ('reviewed', 'integrated'):
        if review is None:
            hold_refusals[dimension] = unreadable
            continue
        try:
            # The same voids and journal the canonical readers use
            # (kittrial-5bb.272 review item 1): a voided release-hold reads held here too.
            lifecycle.require_unheld_fact(issue, dimension, task, operators=operators, journal=project)
        except ValueError as error:
            hold_refusals[dimension] = str(error)
    from coordination import merge_task_row, require_unheld_merge_task
    try:
        # kittrial-jszp: the merge-acquire receipt replays read this; a duplicated row
        # is refused as the acquire refuses it (task_state above takes the first row).
        require_unheld_merge_task(merge_task_row(rows, task), task, operators, project)
    except ValueError as error:
        hold_refusals['merge-acquire'] = str(error)
    affordances = {}
    for dimension in lifecycle.DIMENSIONS:
        why = None if coordinate else 'Current coordinate permission is required'
        if why is None and scope is None:
            why = 'Set a lifecycle scope first'
        if why is None and dimension in ('reviewed', 'integrated'):
            if review is None:
                why = unreadable
            else:
                try:
                    lifecycle.require_unheld_fact(issue, dimension, task, operators=operators, journal=project)
                except ValueError as error:
                    why = str(error)
            if why is None:
                why = reason
        affordances[dimension] = dict(allowed=why is None, reason=why)
        if dimension == 'integrated':
            affordances[dimension]['passed'] = dict(allowed=why is None and mark_reason is None,
                                                    reason=why or mark_reason)
    return dict(task=task, scope=scope, scope_token=content_hash(scope) if scope is not None else None,
                facts=facts, contribution=(review or {}).get('contribution'),
                standing_approval=approval, approval_reason=reason, hold_refusals=hold_refusals,
                scope_write=dict(allowed=coordinate, reason=None if coordinate else 'Current coordinate permission is required'),
                affordances=affordances, mark_writer_enabled=mark_writes is True)


def _event_payload(events, event_id):
    event = lifecycle.native_event(events.get(event_id)) if event_id else None
    return (event or {}).get('payload')


def _scope_evidence(events, scope):
    """The newest trusted scope event for ``scope``: ``(event_id, operation_id)``.

    Both are ``None`` when there is no scope or no readable scope event; a legacy
    scope without a comparable native order supplies neither.
    """
    if scope is None:
        return None, None
    newest = None
    for row in events.values():
        event = lifecycle.native_event(row)
        payload = (event or {}).get('payload')
        if (payload is None or payload.get('dimension') != 'lifecycle-scope'
                or payload.get('scope') != scope):
            continue
        order = event.get('order')
        if order is not None and (newest is None or order > newest[0]):
            newest = (order, row.get('id'), payload['operation_id'])
    return (newest[1], newest[2]) if newest else (None, None)


def _scope_operation_id(events, scope):
    """The operation identity of the newest trusted scope event for ``scope``."""
    return _scope_evidence(events, scope)[1]


def _routes(project_name, task):
    base = '/v1/projects/%s/tasks/%s' % (project_name or '{project}', task)
    return dict(scope='POST ' + base + '/lifecycle/scope',
                reviewed='POST ' + base + '/lifecycle/facts/reviewed',
                integrated='POST ' + base + '/lifecycle/facts/integrated',
                release='POST /v1/projects/%s/merge-slot/release' % (project_name or '{project}'))


def _next_steps(issue, state, events, journal, held, project_name):
    """The writes still owed, in order, with the identity to reuse when recorded.

    A committed write names the operation identity its native event carries and its
    canonical fact: the native event id for the scope and the facts, the host mark
    sha256 for the integrated mark. A write not yet attempted has neither (the caller
    mints the key). The integration mark is issued by the integrated fact's own
    request. The server keeps no identity or fact for a slot release, so that row
    says so instead of inventing one.
    """
    task = issue['id']
    scope = state['scope']
    facts = state['facts']
    routes = _routes(project_name, task)
    scope_event, scope_operation = _scope_evidence(events, scope)
    steps = [dict(step='scope', route=routes['scope'],
                  state='committed' if scope is not None else 'not-attempted',
                  operation_id=scope_operation if scope is not None else None,
                  fact=scope_event if scope is not None else None)]
    for dimension in ('reviewed', 'integrated'):
        passed = facts[dimension]['value'] == 'passed'
        payload = (_event_payload(events, facts[dimension]['event_id']) or {}) if passed else {}
        steps.append(dict(step=dimension, route=routes[dimension],
                          state='committed' if passed else 'not-attempted',
                          operation_id=payload.get('operation_id') if passed else None,
                          fact=facts[dimension]['event_id'] if passed else None))
    mark = dict(step='integrated-mark', route=routes['integrated'], automatic=True,
                operation_id=steps[2]['operation_id'] if facts['integrated']['value'] == 'passed' else None,
                fact=None)
    if facts['integrated']['value'] != 'passed':
        mark.update(state='not-attempted', reason=None)
    elif journal['invalid']:
        mark.update(state='unknown', reason=journal['invalid'][0][:300])
    elif (journal['entries'].get(facts['integrated']['event_id']) is not None
          and project_name is not None
          and marks.matches(journal['entries'][facts['integrated']['event_id']],
                            project_name, events.get(facts['integrated']['event_id']))):
        entry = journal['entries'][facts['integrated']['event_id']]
        mark.update(state='committed', fact=entry['sha256'], reason=None)
    else:
        mark.update(state='unknown',
                    reason='The native integration exists but its host mark is not confirmed; an operator repairs the mark family')
    steps.append(mark)
    release = dict(step='slot-release', route=routes['release'],
                   state='not-attempted' if held else 'not-held',
                   operation_id=None, fact=None,
                   operation_id_note='The release takes the caller\'s own Idempotency-Key; the server records no identity for it.',
                   fact_note='A slot release has no native fact; the server records only the operation audit.')
    steps.append(release)
    return steps


def integration_check(task, actor, run, project, *, target=None, project_name=None,
                      operators=None, owners=None, parties=None, by_agent=None):
    """The read-only merge check: the writers' checks, honest gaps, and next writes.

    Every allowed/refused decision is the writer's own function and sentence:
    :func:`standing_approval`, :func:`source_matches`, :func:`held_slot`,
    :func:`mark_admission`'s family read and ``lifecycle.require_unheld_fact`` /
    ``lifecycle.reverted_integrations``. A refusal is an answer (HTTP 200), not an
    error. This reads and writes nothing.
    """
    rows = lifecycle.read_event_rows(run)
    issue, state = task_state(rows, task)
    scope = state['scope']
    events = {row.get('id'): row for row in rows
              if isinstance(row, dict) and row.get('issue_type') == 'event'}
    try:
        _, review = review_state(issue, operators, project)
    except ValueError as error:
        review = None
        unreadable = ('the review chain of this task cannot be read (%s), so a hold it may '
                      'carry cannot be seen; an operator repairs the chain' % str(error)[:120])
    contribution = (review or {}).get('contribution')
    checks = []

    approval = dict(check='approval', allowed=False, reason=None)
    try:
        approved = standing_approval(issue, operators, owners, project)
        party = approved_party(approved, issue, parties, by_agent)
    except LifecycleError as error:
        approval['reason'] = str(error)
    except ValueError as error:
        approval['reason'] = unreadable if review is None else str(error)
    else:
        approval.update(allowed=True, contribution_id=approved['id'], commit=approved['commit'],
                        author=approved['author'], approver=approved['approver'], party=party)
    if isinstance((review or {}).get('ci'), dict):
        approval['ci'] = review['ci']
    elif (review or {}).get('ci_malformed'):
        approval['ci_malformed'] = True
    checks.append(approval)

    source = dict(check='source_commit', allowed=False, reason=None,
                  source_commit=(scope or {}).get('source_commit'),
                  contribution_commit=(contribution or {}).get('commit'))
    if review is None:
        source['reason'] = unreadable
    else:
        try:
            source_matches(scope, contribution)
        except LifecycleError as error:
            source['reason'] = str(error)
        else:
            source['allowed'] = True
    checks.append(source)

    slot_row = dict(check='slot', allowed=False, reason=None, holder=None, target=None)
    held = False
    try:
        slot = held_slot(run, project, actor, task)
    except LifecycleError as error:
        slot_row['reason'] = str(error)
        from web_merge_slot import SlotError, snapshot
        try:
            slot = snapshot(run, project)
        except SlotError:
            slot = None
        if slot is not None:
            slot_row['holder'] = slot.get('holder')
            slot_row['target'] = (slot.get('context') or {}).get('target')
            slot_row['available'] = slot.get('available')
    else:
        held = True
        slot_row.update(allowed=True, holder=slot.get('holder') if slot else actor,
                        target=(slot.get('context') or {}).get('target') if slot else None,
                        available=False)
    if target is not None:
        slot_row['requested_target'] = target
        slot_row['target_matches'] = target == slot_row.get('target')
    checks.append(slot_row)

    hold = dict(check='hold', allowed=False, reason=None)
    if review is None:
        hold['reason'] = unreadable
    else:
        try:
            # The same native check both writers run before reviewed/integrated.
            for dimension in ('reviewed', 'integrated'):
                lifecycle.require_unheld_fact(issue, dimension, task, operators=operators, journal=project)
        except ValueError as error:
            hold['reason'] = str(error)
        else:
            hold['allowed'] = True
    checks.append(hold)

    revert_row = dict(check='reverted', allowed=False, reason=None,
                      integration_commit=(scope or {}).get('integration_commit'),
                      reverted_commits=[])
    try:
        reverted = lifecycle.reverted_integrations(rows, operators, project)
    except ValueError as error:
        revert_row['reason'] = str(error)
    else:
        mine = sorted(commit for owner, commit in reverted if owner == task)
        revert_row['reverted_commits'] = mine
        commit = (revert_row['integration_commit'] or '').lower()
        if commit and commit in mine:
            revert_row['reason'] = ('integration commit was reverted by an operator revert record: '
                                    + revert_row['integration_commit'])
        else:
            revert_row['allowed'] = True
            if not commit:
                revert_row['note'] = ('No integration commit is recorded yet, so no host revert record '
                                      'can name it.')
    checks.append(revert_row)

    journal = marks.read_journal(project)
    return dict(task=dict(id=issue.get('id'), title=issue.get('title'), status=issue.get('status'),
                          assignee=issue.get('assignee')),
                contribution=contribution,
                review_state=(review or {}).get('review_state'),
                target=target,
                checks=checks,
                unchecked=[dict(row) for row in UNCHECKED],
                next=_next_steps(issue, state, events, journal, held, project_name),
                merge_ready=all(row['allowed'] for row in checks))


def apply(body, actor, run, project, project_name, operation_id, *, authority,
          parties, mark_writes=False, operators=None, owners=None, by_agent=None,
          ci_gate=lifecycle.run_evidence._NOT_PASSED, review_writes=lifecycle.run_evidence._NOT_PASSED):
    operation, payload = validate(body, actor, operation_id)
    if operation == 'read':
        raise LifecycleError(422, 'Use the lifecycle read path')
    if not callable(authority) or authority() is not True:
        raise LifecycleError(403, 'Verified live coordinate authority is required in this project')
    rows = lifecycle.read_event_rows(run)
    issue, state = task_state(rows, body['task'])
    index = lifecycle._operation_index(rows)
    prior = index.get(operation_id)
    if prior is not None and prior[0] != payload:
        raise LifecycleError(409, 'Operation identity already names different lifecycle content')
    # Exact native retry precedes CAS: the successful scope itself moved the
    # token. The guarded HTTP identity separately binds the original CAS input.
    if prior is None:
        token = content_hash(state['scope']) if state['scope'] is not None else None
        if operation == 'scope' and body['expected_scope_token'] != token:
            raise LifecycleError(409, 'Lifecycle scope changed; read it again before writing')
        if operation == 'fact' and state['scope'] != payload['scope']:
            raise LifecycleError(409, 'Lifecycle scope changed; use the current scope')
    strict = payload['dimension'] in ('reviewed', 'integrated')
    if strict:
        try:
            # The same voids and journal the canonical readers use
            # (kittrial-5bb.272 review item 1): a voided release-hold reads held here too.
            lifecycle.require_unheld_fact(issue, payload['dimension'], body['task'],
                                          operators=operators, journal=project)
        except ValueError as error:
            raise LifecycleError(409, str(error)) from None
        approved_source(issue, payload['scope'], operators, owners, project, parties, by_agent)
        held_slot(run, project, actor, body['task'])
    marked = payload['dimension'] == 'integrated' and payload['value'] == 'passed'
    if marked:
        try:
            mark_admission(project, mark_writes, prior[1] if prior else None)
        except LifecycleError as error:
            if prior:
                raise LifecycleUncertain('Native integration exists but its host mark is unconfirmed: ' + str(error)) from None
            raise
    # Re-read permission immediately before the native effect. The endpoint
    # retains both locks across the approval, scope, holder and permission checks.
    if authority() is not True:
        raise LifecycleError(403, 'Coordinate authority changed before the lifecycle write')
    # Dispatch through the shared native writer so added native policy gates
    # remain on this route too. Web authority/approval checks above are mandatory
    # regardless of the optional host author/independence switches.
    try:
        result = lifecycle.apply_native(payload, actor, run, operators=operators, journal=project, owners=owners,
                                        ci_gate=ci_gate, review_writes=review_writes)
    except ValueError as error:
        if getattr(run, 'attempted_write', None) is False:
            # Preserve the shared native refusal sentence in full. A refusal
            # after a possible write must remain uncertain in the guarded path.
            raise LifecycleError(409, str(error), 'run-evidence' if isinstance(
                error, lifecycle.run_evidence.RunEvidenceRefusal) else None) from None
        raise LifecycleUncertain('Native lifecycle effect is unconfirmed: ' + str(error)) from error
    if marked:
        try:
            fresh = lifecycle.read_event_rows(run)
            event = next((r for r in fresh if r.get('id') == result['event_id']), None)
            descriptor = dict(route=marks.route_for(project_name, body['task']),
                              capability='coordinate', project=project_name)
            journal = marks.read_journal(project)
            existing = journal['entries'].get(result['event_id']) if not journal['invalid'] else None
            if existing is not None and marks.matches(existing, project_name, event):
                mark = existing
            else:
                mark = marks.issue(project, project_name, event, descriptor, enabled=mark_writes)
            result = dict(result, mark_sha256=mark['sha256'])
        except Exception as error:
            raise LifecycleUncertain('Native integration exists but host mark publication is unconfirmed: ' + str(error)) from error
    return dict(result, task=body['task'], dimension=payload['dimension'], value=payload['value'],
                operation_id=operation_id, actor=actor, scope_token=content_hash(payload['scope']))
