"""A reviewer's recommendation on a contribution: advice, never a decision (kittrial-5bb.115).

A reviewer who finds nothing to change could only approve or say nothing, and a reviewing
agent cannot approve, so its finding lived in a chat window and the person who approves
had nothing on the task to act on. A recommendation is a record that says "I reviewed
this contribution and recommend approval", with a bounded summary of what was checked and
what was not, and optional notes.

It lives BESIDE the contribution-review chain, under its own prefix, as the integration
revert record does. That is deliberate:

* A kit that predates it does not look for the prefix, so it ignores the record
  completely: its review, brief and work reads are unchanged and no chain can fail. No
  write switch is needed, and a rollback loses only the display of the recommendation.
* It never moves the chain's ``latest_comment_id``, so a recommendation cannot make the
  owner's ``approve`` stale and reviewers do not race each other.
* It never changes whether approval is allowed, never resolves or creates an item, and
  is never an approval. Nothing in ``review_workflow`` reads it.

Because it is outside the chain, every reader validates it in full: a comment with this
prefix is shown as a recommendation only when it is a valid record, names the task's
CURRENT contribution and that contribution's commit, was written after the contribution
by someone who is neither its author nor the task's assignee (the name rule of the
follow-on gate, ``review_workflow.author_key``), and no decision on that contribution was
written after it. Anything else is ignored. So a raw comment posted on a kit that did not
reserve the prefix can never display as a recommendation unless it would have been
accepted here.

There is no operator void and no withdrawal for a recommendation: a wrong one lapses at
the next decision or revision. While one stands, the same actor's second one for that
contribution is refused (kittrial-5bb.154); a reviewer who wants changes instead requests
changes, which makes it lapse. Two standing ones by one actor, stored by an earlier kit,
are read as the newest.
"""
import json
import re

import record_json
import review_workflow
from requirements import canonical_bytes

PREFIX = 'Kind: review-recommendation-v1\n'
OPERATION = 'recommend'
FIELDS = {'schema_version', 'operation', 'operation_id', 'task', 'contribution', 'commit', 'verdict', 'summary',
          'items'}
OPTIONAL_FIELDS = frozenset({'override_decision_id'})
SERVER_FIELDS = frozenset({'reviewer_lane', 'reviewer_vendor', 'author_verified', 'author_party', 'lane_vendor_provenance'})
#: The only verdict. A reviewer who wants changes writes request-changes; "approve with
#: notes" is this verdict with ``items``.
VERDICTS = ('approve',)
SUMMARY_MAX = 1200
ITEM_TEXT_MAX = 1000
ITEMS_MAX = 20
PAYLOAD_MAX_BYTES = 24000
#: At most this many standing recommendations are read for one contribution (the newest).
READ_MAX = 20
#: How many of the standing recommendations are returned with their whole content.
FULL_MAX = 5
COMMIT = re.compile(r'(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})')
#: The review states in which a recommendation may be written and stands.
OPEN_STATES = ('awaiting-review',)
#: Chain operations that are a decision on a contribution: one written after a
#: recommendation makes it lapse.
DECISIONS = ('request-changes', 'approve')


def help_limits():
    """The limits for the machine-readable ``review`` help."""
    return {'recommend summary': '1..%d characters' % SUMMARY_MAX,
            'recommend items': '0..%d notes, each text <= %d characters' % (ITEMS_MAX, ITEM_TEXT_MAX),
            'recommend verdict': ' or '.join(VERDICTS),
            'recommend payload': '<= %d KB canonical bytes' % (PAYLOAD_MAX_BYTES // 1000)}


def _text(value, name, limit):
    if not isinstance(value, str):
        raise ValueError('%s: expected text (limit %d characters)' % (name, limit))
    if len(value) > limit:
        raise ValueError('%s: %d characters, the limit is %d' % (name, len(value), limit))
    if '\x00' in value or not value.strip():
        raise ValueError('%s: must not be empty (limit %d characters)' % (name, limit))


def validate(payload, task, *, allow_server_fields=False):
    """Shape of one recommendation record (optional-field-aware per PLAN r4 N1/M4). Raises ValueError."""
    allowed = FIELDS | OPTIONAL_FIELDS | (SERVER_FIELDS if allow_server_fields else frozenset())
    if not isinstance(payload, dict) or not (FIELDS <= set(payload) <= allowed):
        raise ValueError('Invalid recommendation fields: expected exactly ' + ', '.join(sorted(FIELDS)))
    if 'override_decision_id' in payload and payload['override_decision_id'] is not None:
        import dispatch_pairing
        dispatch_pairing.parse_decision_ref(payload['override_decision_id'])
    if allow_server_fields:
        if 'reviewer_lane' in payload and (not isinstance(payload['reviewer_lane'], str) or not payload['reviewer_lane'].strip()):
            raise ValueError('Invalid reviewer_lane')
        if 'reviewer_vendor' in payload:
            import dispatch_pairing
            if payload['reviewer_vendor'] not in dispatch_pairing.VENDORS:
                raise ValueError('Invalid reviewer_vendor')
        if 'author_verified' in payload and not isinstance(payload['author_verified'], bool):
            raise ValueError('Invalid author_verified')
        if 'author_party' in payload:
            ap = payload['author_party']
            if (not isinstance(ap, list) or len(ap) not in (1, 2)
                    or not all(isinstance(x, str) and x for x in ap)):
                raise ValueError('Invalid author_party')
    if type(payload['schema_version']) is not int or payload['schema_version'] != 1 or payload['task'] != task:
        raise ValueError('Invalid recommendation version/task')
    if payload['operation'] != OPERATION:
        raise ValueError('Invalid recommendation operation')
    review_workflow.identity(task)
    review_workflow.identity(payload['operation_id'])
    review_workflow.identity(payload['contribution'])
    if not isinstance(payload['commit'], str) or not COMMIT.fullmatch(payload['commit']):
        raise ValueError('commit: require the exact 40/64 hexadecimal commit of the contribution')
    if payload['verdict'] not in VERDICTS:
        raise ValueError('verdict: expected %s (a reviewer who wants changes writes request-changes)'
                         % ' or '.join(VERDICTS))
    _text(payload['summary'], 'summary', SUMMARY_MAX)
    items = payload['items']
    if not isinstance(items, list) or len(items) > ITEMS_MAX:
        raise ValueError('items: expected a list of at most %d notes' % ITEMS_MAX)
    seen = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != {'id', 'text'}:
            raise ValueError('items[%d]: expected exactly id and text' % index)
        review_workflow.identity(item['id'])
        _text(item['text'], 'items[%d] (id %s) text' % (index, item['id']), ITEM_TEXT_MAX)
        if item['id'] in seen:
            raise ValueError('items[%d]: duplicate note id %s' % (index, item['id']))
        seen.add(item['id'])
    if len(canonical_bytes(payload)) > PAYLOAD_MAX_BYTES:
        raise ValueError('Recommendation payload: %d canonical bytes, the limit is %d'
                         % (len(canonical_bytes(payload)), PAYLOAD_MAX_BYTES))
    return payload


def check_plain_text(payload, *, stored=False):
    """The plain-text rule of review records, on the write path and again on every read."""
    review_workflow.plain_text(payload['summary'], 'summary', stored=stored)
    for item in payload['items']:
        review_workflow.plain_text(item['text'], 'note text', stored=stored)


def _records(issue):
    """Every structurally valid recommendation comment of a task, in native order.

    ``(position, payload, comment)``. A comment that carries the prefix and is not a
    valid record is skipped and counted: it is never shown and never an error for the
    task (a malformed one must not take the task's review down).
    """
    found, invalid = [], 0
    for position, comment in enumerate(issue.get('comments') or []):
        raw = comment.get('text') if isinstance(comment, dict) else None
        if not isinstance(raw, str) or not raw.startswith(PREFIX):
            continue
        try:
            payload = record_json.loads(raw[len(PREFIX):])
            validate(payload, issue.get('id'), allow_server_fields=True)
            if raw != PREFIX + canonical_bytes(payload).decode():
                raise ValueError('not the canonical bytes of the record')
            # Stored records retain the legacy set: expanding the write rule must not hide them.
            check_plain_text(payload, stored=True)
            review_workflow.identity(str(comment['id']))
            if not isinstance(comment.get('author'), str) or not comment['author'].strip():
                raise ValueError('no native author')
        except (ValueError, KeyError, TypeError):
            invalid += 1
            continue
        found.append((position, payload, comment))
    return found, invalid


def _positions(issue):
    return {str(comment.get('id')): position for position, comment in enumerate(issue.get('comments') or [])
            if isinstance(comment, dict)}


def _view(payload, comment, journal=None):
    view = {'comment_id': str(comment['id']), 'author': comment['author'], 'timestamp': comment.get('created_at'),
            'contribution': payload['contribution'], 'commit': payload['commit'], 'verdict': payload['verdict'],
            'summary': payload['summary'], 'items': [dict(item) for item in payload['items']]}
    if journal is not None:
        from pathlib import Path
        import review_standards
        jpath = Path(journal)
        store = review_standards.HostStandardsStore(jpath, jpath.name)
        if store.inspect_register_raw()[0] != 'none':
            chk_state, rec_std = store.read_recommendation_checks(str(comment['id']), payload.get('operation_id'))
            if chk_state == 'ok' and isinstance(rec_std, dict):
                if isinstance(rec_std.get('checks'), list):
                    view['checks'] = [dict(c) for c in rec_std['checks']]
                if rec_std.get('register_version') is not None:
                    view['register_version'] = rec_std['register_version']
                if rec_std.get('declared_tool') is not None:
                    view['declared_tool'] = rec_std['declared_tool']
                if rec_std.get('declared_model') is not None:
                    view['declared_model'] = rec_std['declared_model']
    return view


#: Said to an actor who has a standing recommendation for the contribution and sends another.
#: It names the two ways on from there; there is no third.
ALREADY_RECOMMENDED = ('%s has already recommended this contribution, and that recommendation stands until the '
                       'contribution is revised or decided. To ask for changes instead, request changes: the '
                       'recommendation then stops counting. A recommendation cannot be withdrawn.')


def standing(issue, state, journal=None):
    """The recommendations a read shows for the task's current contribution: the newest READ_MAX."""
    return [_view(payload, comment, journal=journal) for _, payload, comment in _standing(issue, state)[:READ_MAX]]


def _standing(issue, state):
    """Every recommendation that stands for the task's current contribution, newest first.

    ``state`` is the task's review projection (``review_workflow.project``). A
    recommendation stands when the task is open, its review reads awaiting-review, the
    record names the current contribution and its commit, it was written after that
    contribution by someone other than its author, and no decision on the contribution
    was written after it. One per author (the newest: since kittrial-5bb.154 a second one
    by the same actor is refused when written, and records from before are read this way).

    The task's assignee is refused when the record is WRITTEN, not here: the reader
    sees only who is assigned now, and a task reassigned to someone who had already
    recommended must not lose that recommendation (kittrial-5bb.115 review).
    """
    contribution = (state or {}).get('contribution') or {}
    if not contribution.get('comment_id') or (state or {}).get('review_state') not in OPEN_STATES:
        return []
    if issue.get('status') == 'closed':
        return []
    positions = _positions(issue)
    delivered = positions.get(str(contribution['comment_id']))
    if delivered is None:
        return []
    # The position of the newest decision on this contribution, if any is in the chain.
    decided = -1
    for comment_id, position in positions.items():
        comment = issue['comments'][position]
        raw = comment.get('text') if isinstance(comment, dict) else None
        if not isinstance(raw, str) or not raw.startswith(review_workflow.PREFIX):
            continue
        try:
            record = record_json.loads(raw[len(review_workflow.PREFIX):])
        except ValueError:
            continue
        if isinstance(record, dict) and record.get('operation') in DECISIONS \
                and record.get('contribution') == contribution['comment_id']:
            decided = max(decided, position)
    excluded = {review_workflow.author_key(contribution.get('author'))} - {None, ''}
    records, _ = _records(issue)
    newest = {}
    for position, payload, comment in records:
        if payload['contribution'] != contribution['comment_id']:
            continue
        if payload['commit'].lower() != str(contribution.get('commit') or '').lower():
            continue
        if position < delivered or position < decided:
            continue
        key = review_workflow.author_key(comment['author'])
        if key in excluded:
            continue
        prev = newest.get(key)
        # R8 / R5-08: never let an unverified record hide an already-verified record for the same actor
        if prev is not None and prev[1].get('author_verified') is True and payload.get('author_verified') is not True:
            continue
        newest[key] = (position, payload, comment)        # native order: a later one replaces an earlier one
    return sorted(newest.values(), key=lambda entry: entry[0], reverse=True)


def pairing_projection(issue, state):
    """ONE shared standing-recommendation projection for pre-staging, final approve, and standards (R5-01 / R8 / C06)."""
    projected = []
    for _, r_payload, r_comment in _standing(issue, state):
        projected.append({
            'comment_id': str(r_comment['id']),
            'author': r_comment['author'],
            'contribution': r_payload['contribution'],
            'commit': r_payload['commit'],
            'operation_id': r_payload.get('operation_id'),
            'reviewer_lane': r_payload.get('reviewer_lane'),
            'reviewer_vendor': r_payload.get('reviewer_vendor'),
            'author_verified': bool(r_payload.get('author_verified') is True),
            'author_party': r_payload.get('author_party'),
            'on_behalf_of': r_payload.get('on_behalf_of'),
            'lane_vendor_provenance': r_payload.get('lane_vendor_provenance'),
        })
    return projected


def inprocess_pairing_projection(records):
    """Same shared standing-recommendation projection shape for InProcessBackend pairing and standards (R8 / C06)."""
    projected = []
    for srec in records or ():
        if not isinstance(srec, dict):
            continue
        projected.append({
            'comment_id': str(srec['id']),
            'author': srec['actor'],
            'contribution': srec['contribution_id'],
            'commit': srec['commit'],
            'operation_id': srec.get('operation_id'),
            'reviewer_lane': srec.get('reviewer_lane'),
            'reviewer_vendor': srec.get('reviewer_vendor'),
            'author_verified': bool(srec.get('author_verified') is True),
            'author_party': srec.get('author_party'),
            'on_behalf_of': srec.get('on_behalf_of'),
            'lane_vendor_provenance': srec.get('lane_vendor_provenance'),
        })
    return projected


def block(issue, state, journal=None):
    """The additive reader fields: the newest standing recommendation and who recommends."""
    every = _standing(issue, state)
    views = [_view(payload, comment, journal=journal) for _, payload, comment in every[:READ_MAX]]
    # Every entry names who and when. The newest FULL_MAX also carry their whole content
    # (additive): the web service leaves out a recommendation by the author's own person,
    # and then shows the next one, which it could not do from a name and a time.
    brief = lambda view: {'comment_id': view['comment_id'], 'author': view['author'], 'timestamp': view['timestamp']}
    fields = {'recommendation': views[0] if views else None,
              'recommendations': [dict(view) if index < FULL_MAX else brief(view) for index, view in enumerate(views)],
              'recommended': bool(views)}
    if every:
        # Additive (kittrial-5bb.164): EVERY standing recommendation, uncapped, as the author
        # and the operation id of its record, newest first. The list above is cut at READ_MAX
        # for display; a writer's check must see every one, or a person whose record is not
        # among the newest READ_MAX gets a second one recorded through another agent, and it
        # must recognise the record an exact retry names by its operation id. The same records
        # the list above shows, only not cut. Absent when there is none, as the other
        # off-state additive fields are: a brief with nothing to add gains no bytes.
        fields['recommendation_keys'] = [
            (
                {'author': comment['author'], 'operation_id': payload['operation_id'],
                 'author_verified': bool(payload['author_verified'] is True)}
                if 'author_verified' in payload
                else {'author': comment['author'], 'operation_id': payload['operation_id']}
            )
            for _, payload, comment in every
        ]
    return fields


def execute(rows, task, actor, payload, run, operators=None, journal=None, dispatch_context=None):
    """Validate and append one recommendation. Returns the receipt and the reader block.

    Exact retries (same operation id, same payload, same actor) answer ``reconciled``.
    Nothing here writes to the review chain or changes a task field.
    """
    validate(payload, task)
    review_workflow.text(actor, 'actor', 300)
    matches = [row for row in rows if row.get('id') == task]
    if len(matches) != 1 or matches[0].get('issue_type') == 'event':
        raise ValueError('Task missing, duplicated or is an event')
    issue = matches[0]
    state = review_workflow.project(issue, operators, journal)
    records, _ = _records(issue)
    for _, stored, comment in records:
        if stored['operation_id'] == payload['operation_id']:
            stored_cmp = {k: v for k, v in stored.items() if k not in SERVER_FIELDS}
            if stored_cmp == payload and comment['author'] == actor:
                return dict(comment_id=str(comment['id']), reconciled=True, **block(issue, state, journal=journal))
            raise ValueError('Operation ID already used with different payload or actor')
    check_plain_text(payload)
    if issue.get('status') == 'closed':
        raise ValueError('The task is closed; a recommendation is for a contribution that awaits review')
    contribution = state.get('contribution') or {}
    if not contribution.get('comment_id'):
        raise ValueError('The task has no contribution to recommend')
    if payload['contribution'] != contribution['comment_id']:
        raise ValueError('The recommendation names contribution %s, which is not the task\'s current contribution; '
                         're-read the review and recommend the current one' % payload['contribution'])
    if payload['commit'].lower() != str(contribution.get('commit') or '').lower():
        raise ValueError('The recommendation names a commit that is not the current contribution\'s commit; '
                         're-read the review before recommending')
    if state.get('review_state') not in OPEN_STATES:
        raise ValueError('The contribution reads %s; a recommendation is accepted only while it awaits review'
                         % state.get('review_state'))
    key = review_workflow.author_key(actor)
    if key == review_workflow.author_key(contribution.get('author')) \
            or key == review_workflow.author_key(issue.get('assignee')):
        raise ValueError('Nobody recommends their own contribution: %s is its author or the task\'s assignee'
                         % actor)
    # kittrial-5bb.687.1 S1: vendor-pairing check + server-derived reviewer_lane/reviewer_vendor/author_verified (M4 / R8 / R5-08)
    to_write = dict(payload)
    pairing_override_used = None
    dctx = dispatch_context if isinstance(dispatch_context, dict) else {}
    area_store = dctx.get('area_store')
    if area_store is None and journal is not None:
        from pathlib import Path
        import dispatch_board
        jpath = Path(journal)
        area_store = dispatch_board.HostDispatchStore(jpath, jpath.name)
    board_active = False
    incoming_verified = False
    if area_store is not None:
        import dispatch_authority
        import dispatch_pairing
        prog_store = dctx.get('program_store')
        area_board = area_store.read_raw()
        prog_board = (prog_store.read_raw() if prog_store is not None
                      else dctx.get('unlink_program_board'))
        rec_decision = dispatch_authority.decision_from_dispatch_context(
            dispatch_context, actor=actor, area_project=area_store.project_id, area_store=area_store,
            operators=operators, owners=dctx.get('owners'),
        )
        pr = dispatch_pairing.check_pairing(
            stage='recommend',
            project=area_store.project_id,
            task_id=task,
            area_board=rec_decision.evidence.area_board,
            program_board=(rec_decision.evidence.program_board if rec_decision.evidence.linked_program
                           else rec_decision.evidence.unlink_program_board),
            native_labels=dispatch_pairing.extract_native_labels(issue),
            contribution_id=payload['contribution'],
            commit=payload['commit'],
            reviewer_actor=actor,
            builder_actor=contribution.get('author'),
            override_decision_id=payload.get('override_decision_id'),
            operation_id=payload.get('operation_id'),
            decision_loader=dctx.get('decision_loader'),
            decision=rec_decision,
        )
        if pr.get('active'):
            import dispatch_board as _db_rec
            board_active = True
            rev_lane = pr['reviewer_lane']
            incoming_verified = rec_decision.derive_author_verified(rev_lane)
            to_write['reviewer_lane'] = rev_lane
            to_write['reviewer_vendor'] = pr['reviewer_vendor']
            to_write['author_verified'] = incoming_verified
            to_write['author_party'] = rec_decision.serialize_party()
            ev_ab = rec_decision.evidence.area_board
            ev_pb = (rec_decision.evidence.program_board if rec_decision.evidence.linked_program
                     else rec_decision.evidence.unlink_program_board)
            merged_rec_lanes = dispatch_pairing.merged_lanes(ev_ab, ev_pb)
            rev_prov = _db_rec._snapshot_lane_vendor_provenance(merged_rec_lanes.get(rev_lane))
            if rev_prov is not None:
                to_write['lane_vendor_provenance'] = rev_prov
            pairing_override_used = pr.get('override_used')

    # One standing recommendation for a contribution from each actor (kittrial-5bb.154),
    # refined by R5-08 / R8: on an active board, an earlier unverified (or pre-r5 field-less)
    # record NEVER blocks a later verified recommendation by the same actor (both are kept);
    # at most one verified recommendation per actor is allowed.
    prior_same_actor = [
        r_payload for _, r_payload, r_comment in _standing(issue, state)
        if review_workflow.author_key(r_comment['author']) == key
    ]
    if prior_same_actor:
        has_verified_prior = any(r.get('author_verified') is True for r in prior_same_actor)
        if not (board_active and incoming_verified and not has_verified_prior):
            raise ValueError(ALREADY_RECOMMENDED % actor)

    result = json.loads(run(['comments', 'add', task, PREFIX + canonical_bytes(to_write).decode(), '--json']))
    if pairing_override_used is not None and area_store is not None:
        import dispatch_board
        dispatch_board.record_override_consumption(area_store, pairing_override_used, caller=actor)
    comment = {'id': result['id'], 'text': PREFIX + canonical_bytes(to_write).decode(), 'author': actor,
               'created_at': result.get('created_at')}
    preview = dict(issue, comments=list(issue.get('comments') or []) + [comment])
    return dict(comment_id=str(result['id']), reconciled=False, **block(preview, state, journal=journal))
