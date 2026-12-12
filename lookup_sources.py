"""The project-local decision and requirement sources for lookup.

The caller supplies a runner fixed to the authorized project and a trusted
authority view for decision attestations. The runner follows native.run_bounded
and promises one bounded subprocess for the argument list it receives. This
module has no request input beyond the selection of these two sources.
"""
from datetime import datetime, timezone
import re
import subprocess

import briefing
import decision_attest
import record_json
import requirement_governance
import requirement_http
import requirement_terminal
import reserved_comments
from requirements import content_hash

KINDS = ('decision', 'requirement')
MAX_EXPORT_BYTES = 32 * 1024 * 1024
EXPORT_TIMEOUT = 10
MAX_ROWS = 20000
MAX_DECISION_PROOFS = 512
MAX_REQUIREMENT_RECEIPTS = 2048
MAX_REQUIREMENT_RECEIPT_BYTES = 65536
MAX_REQUIREMENT_SCAN_BYTES = 8 * 1024 * 1024
MAX_REQUIREMENT_SCAN_SECONDS = 5.0
MAX_TEXT = 4096
MAX_TITLE = 512
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')


def result(items=(), issues=(), *, unavailable=False):
    items = sorted(items, key=lambda item: (item['id'], item.get('revision') or 0))
    issues = sorted(set(issues))
    status = 'unavailable' if unavailable else 'partial' if issues else 'complete'
    return dict(status=status, issues=issues, items=items,
                generation=None if unavailable else content_hash(dict(status=status, issues=issues, items=items)))


def native_rows(run):
    """Return healthy in-scope rows and coarse diagnostics with no native text."""
    try:
        finished, overflow = run(['export', '--all'], MAX_EXPORT_BYTES, EXPORT_TIMEOUT)
        if overflow:
            return None, ['snapshot-byte-limit']
        if finished.returncode or not isinstance(finished.stdout, str):
            return None, ['snapshot-unavailable']
        text = finished.stdout
        if len(text.encode('utf-8')) > MAX_EXPORT_BYTES:
            return None, ['snapshot-byte-limit']
    except subprocess.TimeoutExpired:
        return None, ['snapshot-timeout']
    except (OSError, ValueError, UnicodeError):
        return None, ['snapshot-unavailable']

    rows = {}
    seen_ids = set()
    issues = set()
    examined = 0
    for raw in text.split('\n'):
        if not raw.strip():
            continue
        examined += 1
        if examined > MAX_ROWS:
            return None, ['snapshot-row-limit']
        row = record_json.loads_row(raw)
        if not isinstance(row, dict):
            issues.add('unreadable-native-row')
            continue
        if row.get('malformed'):
            issues.add('unreadable-native-row')
        issue = row.get('id')
        # The authorized export establishes scope. Restores retain their old native IDs.
        if not isinstance(issue, str) or not ID.fullmatch(issue):
            issues.add('unreadable-native-row')
            continue
        if issue in seen_ids:
            rows.pop(issue, None)
            issues.add('duplicate-native-row')
            continue
        seen_ids.add(issue)
        if row.get('malformed'):
            continue
        if not all(isinstance(row.get(field, []), list) or row.get(field) is None
                   for field in ('labels', 'comments')):
            issues.add('unreadable-native-row')
            continue
        if (any(not isinstance(label, str) for label in row.get('labels') or [])
                or any(not isinstance(comment, dict) for comment in row.get('comments') or [])):
            issues.add('unreadable-native-row')
            continue
        rows[issue] = row
    return [rows[issue] for issue in sorted(rows)], issues


def date(value, source):
    if isinstance(value, str) and 1 <= len(value) <= 80:
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'), source
        except (ValueError, OverflowError):
            pass
    return None, 'unknown'


def one_line(value, limit, issues):
    if not isinstance(value, str):
        return ''
    value = briefing.inline_context_text(value)
    # Surrogates in imported native strings cannot be emitted as UTF-8.
    value = re.sub(r'[\ud800-\udfff]', '\ufffd', value)
    if len(value) > limit:
        issues.add('text-limit')
    return briefing.clip_context_label(value, limit)['text']


def document(kind, snapshot_id, title, body, *, status, authority, current, date_value, digest, issues, **fields):
    stamp, date_source = date_value
    return dict(kind=kind, id=snapshot_id, title=one_line(title, MAX_TITLE, issues),
                text=one_line(body, MAX_TEXT, issues), status=status, authority=authority,
                current=current, date=stamp, date_source=date_source, digest=digest, **fields)


def decision_source(path, project, rows, state, operators, issues):
    proof_budget = MAX_DECISION_PROOFS
    hits = []
    for row in rows:
        if not decision_attest.is_decision(row) or reserved_comments.is_record_anchor(row):
            continue
        count = len(decision_attest._attestation_comments(row))
        if count > proof_budget:
            issues.add('decision-proof-limit')
            continue
        proof_budget -= count
        try:
            evidence = decision_attest.reading(row, project, path)
            standing = decision_attest._standing(row, project, state, operators, evidence)
            digest = decision_attest.digest(row)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RuntimeError):
            issues.add('unverifiable-decision')
            continue
        trusted_id = standing['id']
        proof = next((record for record in evidence[0] if record['sha256'] == trusted_id), None)
        recorded = date((proof or {}).get('at'), 'attestation')
        if recorded[0] is None:
            recorded = date(row.get('created_at'), 'native-created')
        native_status = row.get('status')
        status = native_status if native_status in ('open', 'in_progress', 'blocked', 'deferred', 'closed') else 'unknown'
        if status == 'unknown':
            issues.add('unverifiable-decision')
        hits.append(document('decision', row['id'], row.get('title'), row.get('description'),
                             status=status, authority=standing['state'],
                             current=standing['state'] == 'counts' and status in ('open', 'in_progress', 'blocked'),
                             date_value=recorded, digest=digest, evidence_id=trusted_id, issues=issues))
    return result(hits, issues)


def requirement_source(path, project, rows, operators, issues):
    try:
        receipts, damaged = requirement_terminal.scan(
            path, project, max_entries=MAX_REQUIREMENT_RECEIPTS,
            max_receipt_bytes=MAX_REQUIREMENT_RECEIPT_BYTES,
            max_total_bytes=MAX_REQUIREMENT_SCAN_BYTES,
            max_seconds=MAX_REQUIREMENT_SCAN_SECONDS)
        if any(entry['id'] is None for entry in damaged):
            return result(issues=(*issues, 'unavailable-requirement-evidence'), unavailable=True)
        items, _ = requirement_http.validated_items(path, project, rows, operators, receipts, damaged)
    except requirement_terminal.ReceiptScanLimit:
        return result(issues=(*issues, 'requirement-proof-limit'), unavailable=True)
    except (OSError, ValueError, TypeError, KeyError):
        return result(issues=(*issues, 'unavailable-requirement-evidence'), unavailable=True)
    hits = []
    by_id = {row['id']: row for row in rows}
    for item in items:
        status = item.get('requirement_state')
        if item.get('unreadable') or status not in ('active', 'withdrawn', 'superseded'):
            issues.add('unverifiable-requirement')
            continue
        accepted = item['accepted']
        pending = item['pending_draft']
        if accepted is not None:
            terminal = status != 'active'
            evidence = item['state'] if terminal else item['acceptance']
            authority = ('validated-terminal' if terminal
                         else 'validated-acceptance' if evidence else 'legacy-acceptance')
            hits.append(requirement_document(
                item, accepted, status if terminal else 'accepted', not terminal and evidence is not None,
                authority, date((evidence or {}).get('at'), 'terminal' if terminal else 'acceptance'),
                by_id[item['id']], issues))
        if pending is not None and status == 'active':
            hits.append(requirement_document(
                item, pending, 'pending' if accepted else 'draft', False, 'validated-revision',
                date((item['pending_author'] or {}).get('at'), 'revision'),
                by_id[item['id']], issues))
    return result(hits, issues)


def requirement_document(item, record, status, current, authority, recorded, native, issues):
    if recorded[0] is None:
        recorded = date(native.get('created_at'), 'native-created')
    return document('requirement', item['id'], record['title'], record['description'],
                    status=status, current=current, authority=authority, date_value=recorded,
                    digest=record['sha256'], issues=issues, key=record.get('key'),
                    revision=record['revision'], record_kind=item['kind'])


def read(project_path, project, *, run, state, operators, kinds=KINDS):
    """Build the selected lookup sources with coverage from one bounded export."""
    requirement_governance.project_name(project)
    if (not isinstance(kinds, (tuple, list)) or not kinds or len(kinds) > len(KINDS)
            or any(kind not in KINDS for kind in kinds) or len(set(kinds)) != len(kinds)):
        raise ValueError('Select the decisions or requirements sources')
    rows, issues = native_rows(run)
    if rows is None:
        return {kind: result(issues=issues, unavailable=True) for kind in kinds}
    rows = [row for row in rows if row.get('issue_type') not in decision_attest.NOT_WORK_TYPES
            and not reserved_comments.is_record_anchor(row)]
    readers = {
        'decision': lambda: decision_source(project_path, project, rows, state, operators, set(issues)),
        'requirement': lambda: requirement_source(project_path, project, rows, operators, set(issues)),
    }
    return {kind: readers[kind]() for kind in kinds}
