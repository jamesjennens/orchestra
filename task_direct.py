"""One bounded, read-only task transaction. No authority or cached decisions here."""
import csv
import io
import os
import re
import secrets
import select
import signal
import threading
import subprocess
import sys
import time
from pathlib import Path

import agent_page_direct as direct
import briefing
import task_evidence


def _quoted(values):
    # Only tokens in the pointer grammar and fixed catalog labels enter SQL.
    if not values or any(not re.fullmatch(r'[a-zA-Z0-9._/#:-]{1,200}', s) for s in values):
        raise ValueError('Unsupported reference')
    return ','.join("'%s'" % v for v in sorted(values))


def _pointers(task, project):
    issues, comments = set(), set()
    # Most checkpoint chains have no native links. A JSON unicode escape
    # could spell even the colon, so inspect those chains in the normal way.
    if not any(body.startswith(briefing.PREFIX) and
               any(token in body for token in ('task:', 'decision:', 'comment:', '\\u'))
               for c in task.get('comments', ()) for body in (c.get('text', ''),)):
        return issues, comments
    current = briefing.checkpoint_state(task, normalize=False)['current']
    if current:
        point = current[0]
        for key, field in (('open_items', 'source'), ('resolved', 'evidence')):
            for item in point[key]:
                for pointer in briefing.parse_context_pointers(item[field]):
                    pid, value = briefing.pointer_target(pointer, project)
                    if pid != project:
                        continue
                    if pointer['kind'] == 'comment':
                        comments.add(value)
                    if pointer['kind'] in ('task', 'decision'):
                        issues.add(value)
    return issues, comments


def _related_sql(db, rows, project, task):
    """Only records and named pointer targets. Unrelated children never enter."""
    from reserved_comments import RECORD_ANCHOR_LABELS
    d = '`%s`' % db
    issues, comments = _pointers(briefing.task_row(rows, task), project)
    labels = {'reference', 'proposal', 'capability', 'contribution-settings', 'requirement', 'interface'}
    if issues or comments:
        labels.update(RECORD_ANCHOR_LABELS)
    sources = [f"SELECT issue_id AS id FROM {d}.labels WHERE label IN ({_quoted(labels)})"]
    want_comments = f"EXISTS (SELECT 1 FROM {d}.labels a WHERE a.issue_id=i.id AND a.label IN ({_quoted(labels)}))"
    if issues:
        sources.append(f"SELECT id FROM {d}.issues WHERE id IN ({_quoted(issues)})")
    if comments:
        ids = _quoted(comments)
        sources.append(f"SELECT issue_id AS id FROM {d}.comments WHERE id IN ({ids})")
        want_comments += f" OR EXISTS (SELECT 1 FROM {d}.comments m WHERE m.issue_id=i.id AND m.id IN ({ids}))"
    # Only task and decision targets can be read without their comments. A
    # correlated IF on every anchor forces a scan even for catalog-only reads.
    count = f"(SELECT COUNT(*) FROM {d}.comments c WHERE c.issue_id=i.id)"
    where = ''
    if issues:
        count = f"IF({want_comments}, {count}, 0)"
        where = f" WHERE {want_comments}"
    columns = ('id', 'issue_type', 'title', 'status', 'close_reason', 'description', 'assignee')
    issue = direct._json_object(columns, 'i')[:-1]
    # Deduplicate candidate ids before joining. Carry large bodies as CSV text,
    # outside the nested JSON, and verify both the count and the byte lengths.
    candidates = (f"SELECT DISTINCT id FROM ({' UNION '.join(sources)}) candidates "
                  f"WHERE id NOT IN ({_quoted({r['id'] for r in rows})})")
    return (
        f"SELECT HEX(CAST({issue}, 'labels', (SELECT JSON_ARRAYAGG(l.label) FROM {d}.labels l WHERE l.issue_id=i.id),"
        f" '_count', {count}) "
        f"AS CHAR)) AS related FROM {d}.issues i JOIN ({candidates}) s ON s.id=i.id ORDER BY i.id;\n"
        "SELECT c.id AS comment_id,c.issue_id,c.author,c.created_at,OCTET_LENGTH(c.text) AS size,c.text "
        f"FROM ({candidates}) i JOIN {d}.comments c ON c.issue_id=i.id{where};\n"
    )


def _related(raw, rows, deadline):
    ids = {r['id'] for r in rows}
    seen = {c['id'] for r in rows for c in r.get('comments', ())}
    selected = {}
    lines = (line.decode('utf-8') for line in io.BytesIO(raw))
    bodies = False
    for fields in csv.reader(lines, strict=True):
        if time.monotonic() >= deadline:
            raise TimeoutError
        if fields == ['related'] or not fields:
            continue
        if fields == ['comment_id', 'issue_id', 'author', 'created_at', 'size', 'text']:
            bodies = True
            continue
        if bodies:
            cid, tid, author, created, size, text = fields
            if not cid or cid in seen or not created or len(text.encode('utf-8')) != int(size):
                raise ValueError('Invalid catalog comment')
            seen.add(cid)
            selected[tid]['comments'].append(dict(id=cid, issue_id=tid, author=author,
                                                  created_at=direct._when(created), text=text))
            continue
        line, = fields
        row = briefing._history_json(bytes.fromhex(line).decode('utf-8'))
        if row['id'] in ids or not direct.ISSUE_ID.fullmatch(row['id']):
            raise ValueError('Ambiguous related task')
        ids.add(row['id'])
        row['comments'] = []
        selected[row['id']] = row
    if not bodies:
        raise ValueError('Incomplete catalog result')
    for row in selected.values():
        if type(row.get('_count')) is not int or len(row['comments']) != row['_count']:
            raise ValueError('Incomplete catalog comments')
        if any(not isinstance(row[k], str) for k in ('title', 'status', 'issue_type')):
            raise ValueError('Invalid related task')
        if row['labels'] is None:
            row['labels'] = []
        if not isinstance(row['labels'], list) or any(not isinstance(label, str) for label in row['labels']):
            raise ValueError('Invalid related labels')
        item = direct._export_issue(row)
        item['comments'] = sorted(row['comments'], key=lambda c: (c['created_at'], c['id']))
        item['labels'] = sorted(row['labels'])
        rows.append(item)
    return _validate_records(rows, deadline)


def _validate_records(rows, deadline):
    import capability_records
    import capability_verification
    import interface_records
    import proposal_records
    import reference_records
    import requirement_records
    import reserved_comments as reserved
    integrated = False
    families = {'capability': capability_records.KIND, 'reference': reference_records.KIND,
                'interface': interface_records.KIND}
    for row in rows:
        if time.monotonic() >= deadline:
            raise TimeoutError
        labels = set(row.get('labels') or ())
        if not labels.intersection(families.keys() | {'requirement', 'contribution-settings', 'proposal'}):
            continue
        for label, family in families.items():
            if label in labels:
                family.existing_revisions(row)
                family.existing_acceptances(row)
        if 'requirement' in labels:
            requirement_records.existing_revisions(row)
            requirement_records.existing_acceptances(row)
            if any(c['text'].startswith('Kind: requirement-owner-state-') for c in row.get('comments', ())):
                import requirement_owner_records
                requirement_owner_records.state_ledger(row)
        for comment in row.get('comments', ()):
            body = comment.get('text', '')
            if not body.startswith('Kind:'):
                continue
            kind = reserved.record_comment_kind(body)
            if kind and kind[2] != 'supported':
                raise ValueError('Unknown candidate record')
            for prefix, parser in ((reserved.CAPABILITY_ALIAS_PREFIX, capability_records.parse_alias),
                                   (reserved.PROPOSAL_PREFIX, proposal_records.parse_revision),
                                   (reserved.PROPOSAL_DISPOSITION_PREFIX, proposal_records.parse_disposition),
                                   (reserved.CONTRIBUTION_SETTINGS_PREFIX, proposal_records.parse_settings),
                                   (reserved.CAPABILITY_VERIFICATION_PREFIX, capability_verification.parse)):
                if body.startswith(prefix) and parser(body) is None:
                    raise ValueError('Unreadable record')
            if 'capability' in labels and body.startswith(reserved.CAPABILITY_VERIFICATION_PREFIX):
                integrated = True
    return integrated


def _read_until(proc, sql, deadline):
    # A random delimiter cannot be confused with lines embedded in CSV text.
    marker = secrets.token_hex(24)
    pending = memoryview((sql + f"SELECT '{marker}' AS boundary;\n").encode('ascii'))
    stop = ('boundary\n' + marker + '\n').encode('ascii')
    output = bytearray()
    while not output.endswith(stop):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        ready, writable, _ = select.select([proc.stdout], [proc.stdin] if pending else [], [], remaining)
        if writable:
            pending = pending[os.write(proc.stdin.fileno(), pending[:select.PIPE_BUF]):]
        if not ready:
            continue
        chunk = os.read(proc.stdout.fileno(), 131072)
        if not chunk:
            raise ValueError('Incomplete query')
        output.extend(chunk)
    del output[-len(stop):]
    return output


class _Expired(BaseException):
    """Do not let a tolerant journal or record reader swallow the deadline."""


def _expire(*_):
    raise _Expired


def read(root, project, task, *, catalogs=True):
    """Bound file I/O and record checks as well as the database client.

    The endpoint runs these reads on its main thread. Never displace an
    existing timer or take signal ownership from another caller.
    """
    if (sys.platform != 'linux' or threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGALRM) != signal.SIG_DFL
            or signal.getitimer(signal.ITIMER_REAL) != (0, 0)):
        return None
    start = time.monotonic()
    previous = signal.signal(signal.SIGALRM, _expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, briefing.DIRECT_TASK_READ_SECONDS + 0.05)
        return _read(root, project, task, catalogs, start + briefing.DIRECT_TASK_READ_SECONDS)
    except _Expired:
        return None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _read(root, project, task, catalogs, deadline):
    """Keep discovery and pointer resolution in one working set, including dirty edits."""
    import admin
    root = Path(root)
    try:
        if admin.config(root).get('brief_direct_read', True) is not True:
            return None
        db = direct.project_database(root, project)
        if direct.database_owners(root).get(db) != [project]:
            return None
        sql = briefing._history_query(db, task, commit=False)
        env = admin.environment(root)
        secret = env.get('DOLT_CLI_PASSWORD')
        env = {k: v for k, v in env.items() if k == 'DOLT_CLI_PASSWORD' or v != secret}
        argv = direct.dolt_argv(root)
        if argv[-2:] != ['--result-format', 'json'] or time.monotonic() >= deadline:
            return None
        argv[-1] = 'csv'
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=root, env=env) as proc:
            try:
                data = _read_until(proc, sql, deadline)
                rows = briefing._decode_history(data, project, task, deadline)
                del data
                if catalogs:
                    related = _read_until(proc, _related_sql(db, rows, project, task), deadline)
                    if not related.startswith(b'related\n'):
                        return None
                # Overlap the native inventory with validation of the catalog ledgers.
                proc.stdin.write(task_evidence.checks(db).encode('ascii'))
                proc.stdin.flush()
                integrated = catalogs and _related(related, rows, deadline)
                raw = _read_until(proc, '', deadline)
                rest, journal, corrections = task_evidence.corrections(
                    raw, root / 'projects' / project, deadline)
                if rest.strip():
                    return None
                more = task_evidence.query(db, journal, integrated, _quoted)
                more += "SELECT 'complete' AS finished;\nCOMMIT;\n"
                output, errors = proc.communicate(more.encode('ascii'), timeout=max(0, deadline-time.monotonic()))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if proc.returncode or errors.strip() or not output.rstrip().endswith(b'finished\ncomplete'):
            return None
        extra = output.rstrip().removesuffix(b'finished\ncomplete')
        task_evidence.merge(extra, rows, journal, corrections, integrated, deadline)
        return rows if time.monotonic() < deadline else None
    except Exception:
        # The ordinary export remains the authority on all unsupported shapes.
        return None
