"""Pure vendor-pairing rules, board activation, and attested override checks (kittrial-5bb.687.1 S1).

Library-only module (no I/O, no __main__ block). Shared by dispatch_board.py,
review_workflow.py, review_recommendations.py, work.py, and http_service.py so
all dispatch queues and both review backends enforce the exact same rules.
"""
import re

VENDORS = ('anthropic', 'openai', 'google', 'other')
ROUTES = ('orchestra', 'file')
ROLES = ('build', 'review', 'delta', 'plan')
OVERRIDE_RULES = ('same-vendor', 'security-two-vendor')

#: Named gate (PLAN r4 X5): interim file-route review-attribution-v1 counts ONLY while True.
#: Set to False once kittrial-5bb.668 (on_behalf_of on recommend) lands.
INTERIM_REVIEW_ATTRIBUTION_ENABLED = True

LANE_ID_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}\Z')
DECISION_REF_RE = re.compile(
    r'^decision:([A-Za-z0-9][A-Za-z0-9_.-]{0,95})/([A-Za-z0-9][A-Za-z0-9_.-]{0,160})@([0-9a-f]{64})\Z'
)
HEX40_RE = re.compile(r'^[0-9a-f]{40}\Z')
HEX64_RE = re.compile(r'^[0-9a-f]{64}\Z')
TAG_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}\Z')


class PairingRefusal(ValueError):
    """Refused pairing, override, authority, or dispatch-board check."""

    def __init__(self, message, *, status=409, code='pairing_refused', partial_commit=False, committed_step=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.partial_commit = bool(partial_commit)
        self.committed_step = committed_step


def normalize_vendor(value):
    if not isinstance(value, str):
        raise PairingRefusal('Invalid vendor: expected one of ' + ', '.join(VENDORS),
                             status=422, code='invalid_vendor')
    v = value.strip().lower()
    if v not in VENDORS:
        raise PairingRefusal('Invalid vendor %r: expected one of %s' % (value, ', '.join(VENDORS)),
                             status=422, code='invalid_vendor')
    return v


def parse_decision_ref(ref):
    """Parse ``decision:<project>/<id>@<64-hex>`` -> ``(project, decision_id, pin_sha256)``."""
    if not isinstance(ref, str):
        raise PairingRefusal(
            'Pairing override refused: decision reference must be decision:<project>/<id>@<64-hex>',
            status=422, code='override_refused',
        )
    m = DECISION_REF_RE.fullmatch(ref.strip())
    if not m:
        raise PairingRefusal(
            'Pairing override refused: decision reference %r must match decision:<project>/<id>@<64-hex>' % (ref,),
            status=422, code='override_refused',
        )
    return m.group(1), m.group(2), m.group(3)


def _parse_kv_pin_line(description, prefix, required_keys):
    """Extract exactly one structured pin line ``<prefix> k=v ...`` from decision description."""
    if not isinstance(description, str):
        raise PairingRefusal(
            'Pairing override refused: decision description is missing a %s line' % prefix,
            status=409, code='override_refused',
        )
    matches = []
    for raw in description.splitlines():
        line = raw.strip()
        if line.startswith(prefix):
            matches.append(line[len(prefix):].strip())
    if len(matches) != 1:
        raise PairingRefusal(
            'Pairing override refused: decision description must contain exactly one %s line (found %d)'
            % (prefix, len(matches)),
            status=409, code='override_refused',
        )
    tokens = matches[0].split()
    parsed = {}
    for tok in tokens:
        if '=' not in tok:
            raise PairingRefusal(
                'Pairing override refused: malformed token %r in %s line' % (tok, prefix),
                status=409, code='override_refused',
            )
        k, v = tok.split('=', 1)
        if not k or not v or k in parsed:
            raise PairingRefusal(
                'Pairing override refused: duplicate or empty field %r in %s line' % (k, prefix),
                status=409, code='override_refused',
            )
        parsed[k] = v
    if set(parsed) != set(required_keys):
        raise PairingRefusal(
            'Pairing override refused: %s line must have exact fields %s (got %s)'
            % (prefix, ', '.join(sorted(required_keys)), ', '.join(sorted(parsed))),
            status=409, code='override_refused',
        )
    return parsed


def parse_override_line(description):
    """Parse ``Override-pairing: project=<p> task=<t> target=<tgt> lane=<lane> rule=<rule>``."""
    parsed = _parse_kv_pin_line(
        description, 'Override-pairing:', ('project', 'task', 'target', 'lane', 'rule')
    )
    if '*' in parsed['lane'] or not LANE_ID_RE.fullmatch(parsed['lane']):
        raise PairingRefusal(
            'Pairing override refused: override lane %r must name an exact lane id (wildcards forbidden)'
            % (parsed['lane'],),
            status=409, code='override_refused',
        )
    if parsed['rule'] not in OVERRIDE_RULES:
        raise PairingRefusal(
            'Pairing override refused: rule %r must be one of %s'
            % (parsed['rule'], ', '.join(OVERRIDE_RULES)),
            status=409, code='override_refused',
        )
    if '*' in parsed['target'] or not parsed['target'].strip():
        raise PairingRefusal(
            'Pairing override refused: target %r must name an exact contribution/commit/queue target'
            % (parsed['target'],),
            status=409, code='override_refused',
        )
    return parsed


def parse_clear_security_line(description):
    """Parse ``Clear-security: project=<p> task=<t>`` (X7)."""
    return _parse_kv_pin_line(description, 'Clear-security:', ('project', 'task'))


def parse_unlink_dispatch_line(description):
    """Parse ``Unlink-dispatch: project=<area> program=<program>`` (X3)."""
    return _parse_kv_pin_line(description, 'Unlink-dispatch:', ('project', 'program'))


def _require_decision(decision):
    import dispatch_authority
    if not isinstance(decision, dispatch_authority.AuthorityDecision):
        raise TypeError('decision must be a dispatch_authority.AuthorityDecision instance')
    return decision


def verify_attested_decision(
    decision_ref,
    *,
    decision,
    decision_row=None,
    decision_journal=None,
    require_caller_pm=True,
    item_label='<item>',
):
    """Verify decision:<project>/<id>@<64-hex> live attestation, pin match, and PM/standing role (C07 / F7: required decision)."""
    import decision_attest

    dec = _require_decision(decision)
    if require_caller_pm and not dec.is_pm:
        raise PairingRefusal(
            'Pairing override refused for %s: PM standing is required '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; decision status: forbidden).'
            % item_label,
            status=403, code='override_refused',
        )
    dec_project, dec_id, pin_sha = parse_decision_ref(decision_ref)
    if not isinstance(decision_row, dict) or decision_row.get('id') != dec_id:
        raise PairingRefusal(
            'Pairing override refused for %s: decision %s/%s not found '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; decision status: missing).'
            % (item_label, dec_project, dec_id),
            status=409, code='override_refused',
        )
    if not decision_attest.is_decision(decision_row):
        raise PairingRefusal(
            'Pairing override refused for %s: %s/%s is not a decision row '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; decision status: not-a-decision).'
            % (item_label, dec_project, dec_id),
            status=409, code='override_refused',
        )
    found = decision_attest.standing(
        decision_row, dec_project, dec.authority_state, dec.operators, decision_journal
    )
    if found.get('state') != 'counts' or found.get('id') != pin_sha:
        reason = 'attestation pin mismatch' if found.get('state') == 'counts' else 'decision does not count'
        raise PairingRefusal(
            'Pairing override refused for %s: %s '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; decision status: %s).'
            % (item_label, reason, found.get('state')),
            status=409, code='override_refused',
        )
    role = found.get('role')
    if not decision.decision_attester_counts(dec_project, role, author=found.get('author')):
        raise PairingRefusal(
            'Pairing override refused for %s: attester role %r in %s does not hold PM standing '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; decision status: %s).'
            % (item_label, role, dec_project, found.get('state')),
            status=403, code='override_refused',
        )
    return {
        'decision_ref': 'decision:%s/%s@%s' % (dec_project, dec_id, pin_sha),
        'decision_project': dec_project,
        'decision_id': dec_id,
        'pin': pin_sha,
        'role': role,
        'standing': found,
        'row': decision_row,
    }


def _program_lists_area(program_board, project):
    if not isinstance(program_board, dict):
        return False
    for lane in (program_board.get('lanes') or {}).values():
        if isinstance(lane, dict) and project in (lane.get('areas') or ()):
            return True
    return False


def _has_active_local_lane(area_board):
    if not isinstance(area_board, dict):
        return False
    for lane in (area_board.get('lanes') or {}).values():
        if isinstance(lane, dict) and lane.get('active', True):
            return True
    return False


def evaluate_board_activation(
    *,
    decision,
    item_label='<item>',
):
    """Consume pre-derived BoardActivation from AuthorityDecision (B3: zero re-derivation)."""
    dec = _require_decision(decision)
    dec.activation.raise_if_refused(item_label=item_label)
    return dec.activation


def merged_lanes(area_board=None, program_board=None):
    """Merge local and shared lane registries (keyed by lane_id)."""
    lanes = {}
    if isinstance(program_board, dict):
        for lid, rec in (program_board.get('lanes') or {}).items():
            if isinstance(rec, dict):
                lanes[lid] = rec
    if isinstance(area_board, dict):
        for lid, rec in (area_board.get('lanes') or {}).items():
            if isinstance(rec, dict):
                lanes[lid] = rec
    return lanes


def find_lane_by_actor(lanes, actor):
    """Resolve an Orchestra actor name to its registered lane record, or None."""
    if not isinstance(actor, str) or not actor:
        return None
    for lid, rec in lanes.items():
        if rec.get('actor') == actor:
            return rec
    return None


def attribution_key(project, task_id, contribution_id, commit):
    return '%s|%s|%s|%s' % (project, task_id, contribution_id, str(commit or '').lower())


def extract_native_labels(row):
    """C04 / R5: Extract validated native task labels tuple from a task row, or None if missing/malformed.

    Never collapses a missing 'labels' field or non-list/non-string value into ().
    """
    if not isinstance(row, dict) or 'labels' not in row:
        return None
    raw = row['labels']
    if not isinstance(raw, (list, tuple)) or any(not isinstance(x, str) for x in raw):
        return None
    return tuple(raw)


def is_task_security(
    *,
    task_id,
    native_labels=None,
    area_board=None,
    program_board=None,
    queue_entry=None,
    build_attribution=None,
    decision,
):
    """Sticky security evaluation (B3: consumes AuthorityDecision, zero re-derivation)."""
    dec = _require_decision(decision)
    if area_board is None:
        area_board = dec.evidence.area_board
    if program_board is None:
        program_board = (
            dec.evidence.program_board if dec.evidence.linked_program else dec.evidence.unlink_program_board
        )
    if (native_labels is None
            or not isinstance(native_labels, (list, tuple, set, frozenset))
            or any(not isinstance(lbl, str) for lbl in native_labels)):
        raise PairingRefusal(
            'Security status cannot be verified for %s: authoritative native task labels are unreadable.' % (task_id,),
            status=503, code='labels_unreadable',
        )
    if any(lbl.strip().lower() == 'security' for lbl in native_labels):
        return True
    if isinstance(queue_entry, dict) and queue_entry.get('security') is True:
        return True
    pending_latches = (area_board.get('pending_security_latches') or {}) if isinstance(area_board, dict) else {}
    has_pending_latch = bool(isinstance(pending_latches, dict) and pending_latches)
    sticky = (area_board.get('sticky_security') or {}).get(task_id) if isinstance(area_board, dict) else None
    if isinstance(sticky, dict) and sticky.get('cleared') is True:
        # R12 / [C]: re-check stored security-clear writer's PM standing NOW via decision!
        clear_rec = sticky
        if 'writer_authority' not in clear_rec and isinstance(area_board, dict):
            dec_ref = sticky.get('decision_ref')
            for sc in reversed(area_board.get('security_clears') or ()):
                if isinstance(sc, dict) and sc.get('task_id') == task_id and (not dec_ref or sc.get('decision_ref') == dec_ref):
                    clear_rec = sc
                    break
        area_proj = dec.area_project or (area_board.get('project') if isinstance(area_board, dict) else None)
        clear_valid = decision.recheck_stored_writer(clear_rec, 'pm', target_project=area_proj)
        if clear_valid:
            if has_pending_latch:
                clear_at = str(clear_rec.get('cleared_at') or '')
                latest_pending = max(
                    (str(p.get('recorded_at') or '') for p in pending_latches.values() if isinstance(p, dict)),
                    default='',
                )
                if not clear_at or (latest_pending and latest_pending >= clear_at):
                    return True
            return False
        return True
    if has_pending_latch:
        # C05 / R7: unresolved pending security latch fails closed (counts as security=True)
        return True
    if isinstance(sticky, dict) and sticky.get('security') is True:
        return True
    if isinstance(build_attribution, dict) and build_attribution.get('security') is True:
        return True
    # Also observe any active/completed queue entry on area or program board with security=True
    for board in (area_board, program_board):
        if not isinstance(board, dict):
            continue
        for q in (board.get('queues') or {}).values():
            if not isinstance(q, dict):
                continue
            entries = ([q['current']] if isinstance(q.get('current'), dict) else []) + list(q.get('queue') or [])
            for e in entries:
                if isinstance(e, dict) and e.get('item') == task_id and e.get('security') is True:
                    return True
        for ce in (board.get('completed_entries') or {}).values():
            if isinstance(ce, dict) and ce.get('item') == task_id and ce.get('security') is True:
                return True
    return False


def resolve_builder_info(
    *,
    stage,
    project,
    task_id,
    contribution_id=None,
    commit=None,
    round_id=None,
    area_board=None,
    program_board=None,
    item_label=None,
    decision,
):
    """Contribution-bound builder vendor & party resolution (§2 Verified builder, E3, R12/[C], D08/Q3)."""
    dec = _require_decision(decision)
    linked_program = dec.evidence.linked_program if dec.pm_ceiling else None
    raw_lanes = merged_lanes(area_board, program_board)
    valid_lanes = _filter_valid_lanes(raw_lanes, decision=dec)

    def _check_provenance_entry(prov):
        if not isinstance(prov, dict):
            return False
        if prov.get('identity_edited') is True:
            scope_val = prov.get('owner_scope')
            return decision.recheck_stored_writer(
                {'writer_authority': prov.get('identity_writer_authority')},
                'pm',
                target_project=(linked_program if scope_val == 'shared' else project),
            )
        return True

    def _lane_edit_dependency_valid(rec_obj):
        # D08 / Q3 / R12 / C06: validate snapshotted lane_vendor_provenance captured at first vendor copy;
        # fail closed on ALL pre-r9 legacy records lacking provenance on an identity_edited or vendor-mismatched lane.
        if not isinstance(rec_obj, dict):
            return False
        if 'lane_vendor_provenance' in rec_obj and rec_obj['lane_vendor_provenance'] is not None:
            prov = rec_obj['lane_vendor_provenance']
            if isinstance(prov, list):
                if not prov or not all(_check_provenance_entry(p) for p in prov):
                    return False
            elif not _check_provenance_entry(prov):
                return False
            return True
        # Legacy record (no lane_vendor_provenance): Q3 requires fail-closed on ANY identity_edited lane
        # (even if old lane_identity_edited fields exist) and on ANY vendor mismatch against the live lane!
        if rec_obj.get('lane_identity_edited') is True:
            return False
        b_lane = rec_obj.get('builder_lane') or rec_obj.get('lane_id')
        if b_lane and b_lane in raw_lanes:
            raw_l = raw_lanes[b_lane]
            if isinstance(raw_l, dict):
                if raw_l.get('identity_edited') is True:
                    return False
                if (raw_l.get('vendor') in VENDORS and rec_obj.get('builder_vendor') in VENDORS
                        and raw_l.get('vendor') != rec_obj.get('builder_vendor')):
                    return False
        return True

    def _valid_build_attr(attr):
        if not isinstance(attr, dict) or attr.get('builder_vendor') not in VENDORS:
            return False
        if attr.get('queue_entry_id') is not None:
            req_st = 'build_attribution_writer'
        else:
            req_st = 'verified_contributor'
        if not decision.recheck_stored_writer(attr, req_st, target_project=project):
            return False
        return _lane_edit_dependency_valid(attr)

    target_label = item_label or task_id
    if stage in ('request-review', 'recommend', 'approve'):
        if not contribution_id or not commit:
            raise PairingRefusal(
                'Pairing refused for %s: builder vendor cannot be determined for %s '
                '(missing contribution_id or commit); record a trusted attribution bound to this '
                'contribution/commit first.' % (task_id, target_label),
                status=409, code='unknown_vendor',
            )
        key = attribution_key(project, task_id, contribution_id, commit)
        attr = (area_board.get('build_attributions') or {}).get(key) if isinstance(area_board, dict) else None
        if not _valid_build_attr(attr):
            raise PairingRefusal(
                'Pairing refused for %s: builder vendor cannot be determined for %s '
                '(no valid build-attribution-v1 record for %s@%s); record a trusted attribution bound to '
                'this contribution/commit first.' % (task_id, target_label, contribution_id, commit),
                status=409, code='unknown_vendor',
            )
        b_party = attr.get('builder_party')
        if b_party is None and attr.get('builder_lane'):
            b_party = ['principal', 'lane:' + str(attr['builder_lane'])]
        return {
            'builder_lane': attr.get('builder_lane'),
            'builder_vendor': attr['builder_vendor'],
            'builder_party': b_party,
            'build_attribution': attr,
        }

    # Pre-contribution dispatch queue stages ('enqueue', 'start')
    if contribution_id and commit:
        key = attribution_key(project, task_id, contribution_id, commit)
        attr = (area_board.get('build_attributions') or {}).get(key) if isinstance(area_board, dict) else None
        if _valid_build_attr(attr):
            b_party = attr.get('builder_party')
            if b_party is None and attr.get('builder_lane'):
                b_party = ['principal', 'lane:' + str(attr['builder_lane'])]
            return {
                'builder_lane': attr.get('builder_lane'),
                'builder_vendor': attr['builder_vendor'],
                'builder_party': b_party,
                'build_attribution': attr,
            }
    # Search trusted build/plan queue or completed entries for exact (area, item, round)
    for board in (area_board, program_board):
        if not isinstance(board, dict):
            continue
        for ce in (board.get('completed_entries') or {}).values():
            if not isinstance(ce, dict):
                continue
            if (ce.get('area') == project and ce.get('item') == task_id
                    and (round_id is None or ce.get('round') == round_id)
                    and ce.get('role') in ('build', 'plan')
                    and ce.get('builder_vendor') in VENDORS
                    and _lane_edit_dependency_valid(ce)):
                return {
                    'builder_lane': ce.get('builder_lane') or ce.get('lane_id'),
                    'builder_vendor': ce['builder_vendor'],
                    'build_attribution': None,
                }
        for q in (board.get('queues') or {}).values():
            if not isinstance(q, dict):
                continue
            entries = ([q['current']] if isinstance(q.get('current'), dict) else []) + list(q.get('queue') or [])
            for e in entries:
                if (isinstance(e, dict) and e.get('area') == project and e.get('item') == task_id
                        and (round_id is None or e.get('round') == round_id)
                        and e.get('role') in ('build', 'plan')
                        and e.get('builder_vendor') in VENDORS
                        and _lane_edit_dependency_valid(e)):
                    return {
                        'builder_lane': e.get('builder_lane') or q.get('lane_id'),
                        'builder_vendor': e['builder_vendor'],
                        'build_attribution': None,
                    }
    raise PairingRefusal(
        'Pairing refused for %s: builder vendor cannot be determined for %s '
        '(no trusted build attribution or build queue entry for this item/round); '
        'record a trusted attribution bound to this contribution/commit first.' % (task_id, target_label),
        status=409, code='unknown_vendor',
    )


def _check_override_for_exception(
    *,
    override_decision_id,
    stage,
    operation_id,
    project,
    task_id,
    allowed_targets,
    expected_lane,
    expected_rule,
    area_board,
    decision,
    decision_loader,
):
    """Verify PM override per PLAN r4 §3.1(3) (S2, S3, Note S3) via AuthorityDecision."""
    dec = _require_decision(decision)
    if not override_decision_id:
        return False, None
    dec_project, dec_id, pin_sha = parse_decision_ref(override_decision_id)
    canon_ref = 'decision:%s/%s@%s' % (dec_project, dec_id, pin_sha)
    consumed_map = (area_board.get('consumed_overrides') or {}) if isinstance(area_board, dict) else {}
    existing = consumed_map.get(canon_ref)

    already_consumed_same = False
    if isinstance(existing, dict):
        if (existing.get('project') == project
                and existing.get('task_id') == task_id
                and existing.get('target') in allowed_targets
                and (expected_lane is None or existing.get('lane') == expected_lane)
                and existing.get('rule') == expected_rule):
            stages = existing.get('stages') or {}
            if stage in stages:
                if operation_id and stages[stage] == operation_id:
                    already_consumed_same = True
                else:
                    raise PairingRefusal(
                        'Pairing override refused for %s: decision %s was already consumed for stage %s '
                        '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
                        'project/task/target/lane/rule, and single-use availability are required; '
                        'decision status: already-consumed).' % (task_id, canon_ref, stage),
                        status=409, code='override_refused',
                    )
            else:
                already_consumed_same = True
        else:
            raise PairingRefusal(
                'Pairing override refused for %s: decision %s was already consumed for another exception '
                '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
                'project/task/target/lane/rule, and single-use availability are required; '
                'decision status: already-consumed).' % (task_id, canon_ref),
                status=409, code='override_refused',
            )

    dec_row, dec_journal = (decision_loader(dec_project, dec_id) if callable(decision_loader) else (None, None))
    verified = verify_attested_decision(
        canon_ref,
        decision=dec,
        decision_row=dec_row,
        decision_journal=dec_journal,
        require_caller_pm=not already_consumed_same,
        item_label=task_id,
    )
    parsed = parse_override_line(dec_row.get('description'))
    if (parsed['project'] != project
            or parsed['task'] != task_id
            or parsed['target'] not in allowed_targets
            or (expected_lane is not None and parsed['lane'] != expected_lane)
            or parsed['rule'] != expected_rule):
        raise PairingRefusal(
            'Pairing override refused for %s: Override-pairing line does not match this exception '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; '
            'decision status: mismatch).' % task_id,
            status=409, code='override_refused',
        )
    return True, {
        'decision_ref': canon_ref,
        'project': project,
        'task_id': task_id,
        'target': parsed['target'],
        'lane': parsed['lane'],
        'rule': parsed['rule'],
        'stage': stage,
        'operation_id': operation_id or ('stage-' + stage),
        'already_consumed': already_consumed_same,
        'verified': verified,
    }


def _assigned_reviewers_for_target(area_board, program_board, project, task_id, round_id=None, contribution_id=None):
    """Collect active/queued reviewers for early-guard duplicate-vendor detection on security items."""
    out = []
    for board in (area_board, program_board):
        if not isinstance(board, dict):
            continue
        for lid, q in (board.get('queues') or {}).items():
            if not isinstance(q, dict):
                continue
            entries = ([q['current']] if isinstance(q.get('current'), dict) else []) + list(q.get('queue') or [])
            for e in entries:
                if not isinstance(e, dict):
                    continue
                if e.get('area') != project or e.get('item') != task_id:
                    continue
                if e.get('role') not in ('review', 'delta'):
                    continue
                if contribution_id and e.get('contribution_id') and e.get('contribution_id') != contribution_id:
                    continue
                if round_id and e.get('round') and e.get('round') != round_id:
                    continue
                if e.get('reviewer_vendor'):
                    out.append((lid, e['reviewer_vendor']))
    return out


def _filter_valid_lanes(lanes, *, decision):
    """R12 / [C] / B3: re-check stored PM standing on identity-edited lanes via AuthorityDecision."""
    dec = _require_decision(decision)
    linked_program = dec.evidence.linked_program if dec.pm_ceiling else None
    out = {}
    for lid, rec in lanes.items():
        if not isinstance(rec, dict):
            continue
        if rec.get('identity_edited') is True:
            ok = decision.recheck_stored_writer(
                {'writer_authority': rec.get('identity_writer_authority')},
                'pm',
                target_project=(linked_program if rec.get('owner_scope') == 'shared' else dec.area_project),
            )
            if not ok:
                continue
        out[lid] = rec
    return out


def check_pairing(
    *,
    stage,
    project,
    task_id,
    area_board=None,
    program_board=None,
    native_labels=(),
    contribution_id=None,
    commit=None,
    round_id=None,
    queue_entry=None,
    reviewer_lane_id=None,
    reviewer_actor=None,
    builder_actor=None,
    approver_actor=None,
    standing_recommendations=(),
    existing_reviewers=(),
    same_party_fn=None,
    override_decision_id=None,
    operation_id=None,
    decision_loader=None,
    decision,
):
    """Single shared vendor-pairing evaluator (B3: required kw-only AuthorityDecision, zero re-derivation)."""
    import dispatch_authority

    dec = _require_decision(decision)
    activation = evaluate_board_activation(decision=dec, item_label=task_id)
    r3_state = activation.r3_state
    if not activation.active:
        return {'active': False, 'allowed': True, 'r3_state': r3_state}

    # Q7 / R4: P4 (unverified SSH key) is refused every pairing-gated op on an active board!
    if dec.principal is not None and dec.principal.is_p4:
        raise PairingRefusal(
            'Pairing refused for %s: unverified SSH key (P4) is refused pairing-gated operations on an active board; '
            'enable bound_keys_only and use a principal-bound key.' % task_id,
            status=403, code='forbidden',
        )

    # C07 / F7: ALWAYS use decision.evidence boards (never prefer caller-passed area_board/program_board!)
    eff_area_board = dec.evidence.area_board
    eff_prog_src = (
        dec.evidence.program_board if dec.evidence.linked_program else dec.evidence.unlink_program_board
    )

    def _same_party(left, right):
        return dec.is_same_party(left, right, extra_same_party_fn=same_party_fn)

    # E1: when local_only (RETIRED with active local lane, or STANDALONE), never grant program-derived lanes!
    eff_prog_board = None if activation.local_only else eff_prog_src
    raw_all_lanes = merged_lanes(eff_area_board, eff_prog_board)
    lanes = _filter_valid_lanes(raw_all_lanes, decision=dec)

    def _reviewer_provenance_valid(rec_obj, r_lane_id, r_vendor_val):
        """D08 / Q3 / C06 / G01: validate reviewer lane_vendor_provenance (fail closed on legacy edited/mismatched)."""
        if not isinstance(rec_obj, dict):
            return False
        if 'lane_vendor_provenance' in rec_obj and rec_obj['lane_vendor_provenance'] is not None:
            prov = rec_obj['lane_vendor_provenance']
            entries = prov if isinstance(prov, list) else [prov]
            if not entries:
                return False
            for pe in entries:
                if not isinstance(pe, dict):
                    return False
                if pe.get('identity_edited') is True:
                    scope_val = pe.get('owner_scope')
                    if not decision.recheck_stored_writer(
                        {'writer_authority': pe.get('identity_writer_authority')},
                        'pm',
                        target_project=(decision.linked_program if scope_val == 'shared' else project),
                    ):
                        return False
            return True
        # Legacy record (no lane_vendor_provenance): fail closed if lane is identity_edited OR vendor mismatches!
        if rec_obj.get('lane_identity_edited') is True:
            return False
        raw_l = raw_all_lanes.get(r_lane_id)
        if isinstance(raw_l, dict):
            if raw_l.get('identity_edited') is True:
                return False
            if raw_l.get('vendor') in VENDORS and r_vendor_val in VENDORS and raw_l.get('vendor') != r_vendor_val:
                return False
        return True

    # Restriction check (Q6) on enqueue/start for ANY role
    if stage in ('enqueue', 'start') and reviewer_lane_id:
        lane_rec = lanes.get(reviewer_lane_id)
        if isinstance(lane_rec, dict) and isinstance(queue_entry, dict):
            blocked = set(lane_rec.get('restrictions') or ()) & set(queue_entry.get('tags') or ())
            if blocked:
                raise PairingRefusal(
                    'Pairing refused for %s: lane %s has restriction(s) %s matching entry tags.'
                    % (task_id, reviewer_lane_id, ', '.join(sorted(blocked))),
                    status=409, code='restricted_lane',
                )
        if isinstance(queue_entry, dict):
            role = queue_entry.get('role')
            scope_note = str(queue_entry.get('scope_note') or '').lower()
            is_review_role = role in ('review', 'delta') or (role == 'plan' and 'review' in scope_note)
            if not is_review_role:
                sec = is_task_security(
                    task_id=task_id, native_labels=native_labels,
                    area_board=eff_area_board, program_board=eff_prog_board,
                    queue_entry=queue_entry, decision=dec,
                )
                return {'active': True, 'allowed': True, 'is_security': sec, 'r3_state': r3_state}

    target_str = contribution_id or (commit.lower() if isinstance(commit, str) else None) or (
        '%s:%s' % (task_id, round_id) if round_id else task_id
    )
    builder_info = resolve_builder_info(
        stage=stage,
        project=project,
        task_id=task_id,
        contribution_id=contribution_id,
        commit=commit,
        round_id=round_id,
        area_board=eff_area_board,
        program_board=eff_prog_board,
        item_label=target_str,
        decision=dec,
    )
    bld_lane = builder_info['builder_lane']
    bld_vendor = builder_info['builder_vendor']
    bld_party = builder_info.get('builder_party')
    bld_attr = builder_info['build_attribution']

    is_sec = is_task_security(
        task_id=task_id,
        native_labels=native_labels,
        area_board=eff_area_board,
        program_board=eff_prog_board,
        queue_entry=queue_entry,
        build_attribution=bld_attr,
        decision=dec,
    )

    allowed_targets = set()
    if contribution_id:
        allowed_targets.add(str(contribution_id))
    if isinstance(commit, str) and commit:
        allowed_targets.add(commit.lower())
    if stage in ('enqueue', 'start'):
        if round_id:
            allowed_targets.add('%s:%s' % (task_id, round_id))
            allowed_targets.add(str(round_id))
        if isinstance(queue_entry, dict) and queue_entry.get('entry_id'):
            allowed_targets.add(str(queue_entry['entry_id']))
        allowed_targets.add(task_id)

    # --- Review assignment / recommendation stages ---
    if stage in ('enqueue', 'start', 'request-review', 'recommend'):
        lane_rec = None
        if reviewer_lane_id:
            lane_rec = lanes.get(reviewer_lane_id)
        elif reviewer_actor:
            lane_rec = find_lane_by_actor(lanes, reviewer_actor)
        if not isinstance(lane_rec, dict) or lane_rec.get('vendor') not in VENDORS:
            raise PairingRefusal(
                'Pairing refused for %s: reviewer vendor cannot be determined for %s '
                '(reviewer %r is not a registered lane); record a trusted attribution bound to '
                'this contribution/commit first.'
                % (task_id, target_str, reviewer_lane_id or reviewer_actor),
                status=409, code='unknown_vendor',
            )
        rev_lane = lane_rec['lane_id']
        rev_vendor = lane_rec['vendor']
        override_used = None

        if rev_vendor == bld_vendor:
            ok_ov, ov_payload = _check_override_for_exception(
                override_decision_id=override_decision_id,
                stage=stage,
                operation_id=operation_id,
                project=project,
                task_id=task_id,
                allowed_targets=allowed_targets,
                expected_lane=rev_lane,
                expected_rule='same-vendor',
                area_board=eff_area_board,
                decision=dec,
                decision_loader=decision_loader,
            )
            if not ok_ov:
                raise PairingRefusal(
                    'Pairing refused for %s: reviewer lane %s (vendor %s) matches builder %s '
                    '(vendor %s) for %s; reviewer vendor must differ from builder vendor. '
                    'Supply a PM-attested override_decision_id (decision:<project>/<id>@<pin>) '
                    'pinned to this target, lane and rule to override.'
                    % (task_id, rev_lane, rev_vendor, bld_lane, bld_vendor, target_str),
                    status=409, code='same_vendor',
                )
            override_used = ov_payload

        if is_sec and stage in ('enqueue', 'start', 'request-review'):
            seen = list(existing_reviewers or ()) + _assigned_reviewers_for_target(
                eff_area_board, eff_prog_board, project, task_id, round_id=round_id, contribution_id=contribution_id
            )
            non_bld_vendors = {v for lid, v in seen if v != bld_vendor and lid != rev_lane}
            same_vendor_other = [lid for lid, v in seen if v == rev_vendor and lid != rev_lane]
            if same_vendor_other and len(non_bld_vendors) < 2 and rev_vendor != bld_vendor:
                ok_ov, ov_payload = _check_override_for_exception(
                    override_decision_id=override_decision_id,
                    stage=stage,
                    operation_id=operation_id,
                    project=project,
                    task_id=task_id,
                    allowed_targets=allowed_targets,
                    expected_lane=rev_lane,
                    expected_rule='security-two-vendor',
                    area_board=eff_area_board,
                    decision=dec,
                    decision_loader=decision_loader,
                )
                if not ok_ov:
                    raise PairingRefusal(
                        'Pairing refused for security item %s: reviewer lane %s (vendor %s) duplicates '
                        'existing reviewer vendor %s (%s) for %s; security items require two reviewers '
                        'from two different non-builder vendors (builder vendor: %s). '
                        'Supply a PM-attested override_decision_id (decision:<project>/<id>@<pin>) to override.'
                        % (task_id, rev_lane, rev_vendor, rev_vendor, same_vendor_other[0], target_str, bld_vendor),
                        status=409, code='security_duplicate_vendor',
                    )
                override_used = ov_payload

        return {
            'active': True,
            'allowed': True,
            'is_security': is_sec,
            'builder_lane': bld_lane,
            'builder_vendor': bld_vendor,
            'reviewer_lane': rev_lane,
            'reviewer_vendor': rev_vendor,
            'override_used': override_used,
        }

    # --- Authoritative approve gate ---
    if stage == 'approve':
        qualifying = []
        overridden_candidates = []
        c_commit_l = str(commit or '').lower()
        approver_ref = dec.principal if dec.principal is not None else approver_actor
        builder_ref = bld_party if bld_party is not None else builder_actor

        for rec in (standing_recommendations or ()):
            if not isinstance(rec, dict):
                continue
            if rec.get('author_verified') is not True:
                continue
            if rec.get('contribution') != contribution_id:
                continue
            if str(rec.get('commit') or '').lower() != c_commit_l:
                continue
            rec_party_tuple = dec.resolve_verified_recommendation_party(rec)
            if rec_party_tuple == dispatch_authority.PARTY_UNKNOWN:
                continue
            rec_party_ref = dispatch_authority.serialize_party(rec_party_tuple)
            rec_author = rec.get('author')
            if builder_ref and _same_party(rec_party_ref, builder_ref):
                continue
            if builder_actor and _same_party(rec_party_ref, builder_actor):
                continue
            if approver_ref and _same_party(rec_party_ref, approver_ref):
                continue
            if rec_author and builder_actor and _same_party(rec_author, builder_actor):
                continue
            if rec_author and approver_ref and _same_party(rec_author, approver_ref):
                continue
            r_lane = rec.get('reviewer_lane')
            r_vendor = rec.get('reviewer_vendor')
            if (not r_lane or r_vendor not in VENDORS) and rec.get('on_behalf_of'):
                obo = lanes.get(rec['on_behalf_of'])
                if isinstance(obo, dict):
                    r_lane = obo['lane_id']
                    r_vendor = obo['vendor']
            if not r_lane or r_lane not in lanes or r_vendor not in VENDORS:
                continue
            if not _reviewer_provenance_valid(rec, r_lane, r_vendor):
                continue
            if r_vendor == bld_vendor:
                overridden_candidates.append((r_lane, r_vendor))
                continue
            qualifying.append({'source': 'recommend', 'lane': r_lane, 'vendor': r_vendor})

        if INTERIM_REVIEW_ATTRIBUTION_ENABLED and isinstance(eff_area_board, dict):
            key = attribution_key(project, task_id, contribution_id, commit)
            for ra in (eff_area_board.get('review_attributions') or {}).get(key) or ():
                if not isinstance(ra, dict):
                    continue
                if ra.get('project') != project or ra.get('task_id') != task_id:
                    continue
                if ra.get('contribution_id') != contribution_id or str(ra.get('commit') or '').lower() != c_commit_l:
                    continue
                r_lane = ra.get('reviewer_lane')
                r_vendor = ra.get('reviewer_vendor')
                if not r_lane or r_lane not in lanes or r_vendor not in VENDORS:
                    continue
                lane_scope = ra.get('lane_owner_scope') or (lanes.get(r_lane) or {}).get('owner_scope')
                is_sh_lane = (lane_scope == 'shared')
                req_ra_standing = 'review_attribution_writer_shared' if is_sh_lane else 'review_attribution_writer_local'
                if not decision.recheck_stored_writer(ra, req_ra_standing, target_project=project):
                    continue
                if not _reviewer_provenance_valid(ra, r_lane, r_vendor):
                    continue
                writer_ref = ra.get('writer_authority')
                if approver_ref and writer_ref and _same_party(writer_ref, approver_ref):
                    continue
                if builder_ref and writer_ref and _same_party(writer_ref, builder_ref):
                    continue
                if r_lane == bld_lane or r_vendor == bld_vendor:
                    overridden_candidates.append((r_lane, r_vendor))
                    continue
                qualifying.append({'source': 'review-attribution-v1', 'lane': r_lane, 'vendor': r_vendor})

        distinct_vendors = sorted({q['vendor'] for q in qualifying})
        needed = 2 if is_sec else 1
        if len(distinct_vendors) >= needed:
            return {
                'active': True,
                'allowed': True,
                'is_security': is_sec,
                'builder_lane': bld_lane,
                'builder_vendor': bld_vendor,
                'qualifying_vendors': distinct_vendors,
                'override_used': None,
            }

        if override_decision_id:
            dec_project, dec_id, _ = parse_decision_ref(override_decision_id)
            dec_row, _ = (decision_loader(dec_project, dec_id) if callable(decision_loader) else (None, None))
            parsed_hint = None
            if isinstance(dec_row, dict) and isinstance(dec_row.get('description'), str):
                try:
                    parsed_hint = parse_override_line(dec_row['description'])
                except PairingRefusal:
                    parsed_hint = None
            rule_to_check = parsed_hint['rule'] if parsed_hint else ('security-two-vendor' if is_sec else 'same-vendor')
            lane_to_check = parsed_hint['lane'] if parsed_hint else None
            same_vendor_lanes = {l for l, _ in overridden_candidates}
            qualifying_lanes = {q['lane'] for q in qualifying}
            ok_ov, ov_payload = _check_override_for_exception(
                override_decision_id=override_decision_id,
                stage='approve',
                operation_id=operation_id,
                project=project,
                task_id=task_id,
                allowed_targets=allowed_targets,
                expected_lane=lane_to_check,
                expected_rule=rule_to_check,
                area_board=eff_area_board,
                decision=dec,
                decision_loader=decision_loader,
            )
            if ok_ov:
                if rule_to_check == 'same-vendor' and ov_payload['lane'] in same_vendor_lanes:
                    if not is_sec or len(distinct_vendors) >= 1:
                        return {
                            'active': True,
                            'allowed': True,
                            'is_security': is_sec,
                            'builder_lane': bld_lane,
                            'builder_vendor': bld_vendor,
                            'qualifying_vendors': distinct_vendors,
                            'override_used': ov_payload,
                        }
                if rule_to_check == 'security-two-vendor' and is_sec and ov_payload['lane'] in qualifying_lanes:
                    return {
                        'active': True,
                        'allowed': True,
                        'is_security': is_sec,
                        'builder_lane': bld_lane,
                        'builder_vendor': bld_vendor,
                        'qualifying_vendors': distinct_vendors,
                        'override_used': ov_payload,
                    }
                raise PairingRefusal(
                    'Pairing override refused for %s: named lane %s does not supply a matching %s exception for %s@%s '
                    '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
                    'project/task/target/lane/rule, and single-use availability are required; '
                    'decision status: no-matching-review).'
                    % (task_id, ov_payload['lane'], rule_to_check, contribution_id, commit),
                    status=409, code='override_refused',
                )

        vendors_str = ', '.join(distinct_vendors) if distinct_vendors else 'none'
        if is_sec:
            raise PairingRefusal(
                'Approval refused for security item %s (%s@%s): security items require qualifying '
                'standing reviews bound to this commit from two different non-builder vendors '
                '(builder vendor: %s; observed qualifying reviewer vendors: %s). '
                'Supply a PM-attested override_decision_id (decision:<project>/<id>@<pin>) to override.'
                % (task_id, contribution_id, commit, bld_vendor, vendors_str),
                status=409, code='insufficient_reviews',
            )
        raise PairingRefusal(
            'Approval refused for %s (%s@%s): requires at least 1 qualifying standing review from '
            'a non-builder vendor (builder vendor: %s; observed qualifying reviewer vendors: %s). '
            'Supply a PM-attested override_decision_id (decision:<project>/<id>@<pin>) to override.'
            % (task_id, contribution_id, commit, bld_vendor, vendors_str),
            status=409, code='insufficient_reviews',
        )

    raise PairingRefusal('Unknown pairing stage: %r' % (stage,), status=422, code='invalid_stage')
