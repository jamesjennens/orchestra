"""Narrow native evidence for task reads. Host journals remain authoritative."""
import time

import agent_page_direct as direct
import lifecycle_voids as voids
import briefing


def checks(db):
    comment = direct._json_object(direct.COMMENT_COLUMNS, 'c')
    return (
        f"SELECT HEX(CAST({comment} AS CHAR)) AS correction FROM `{db}`.comments c "
        f"WHERE c.text LIKE 'Kind: lifecycle-event-correction-v1%' LIMIT {voids.MAX_RECORDS + 1};\n"
        f"SELECT 'uncertain' AS flag FROM `{db}`.issues WHERE issue_type='event' "
        "AND LENGTH(CAST(metadata AS CHAR)) >= 750 LIMIT 1;\n")


def _records(raw, deadline):
    for line in raw.splitlines():
        if time.monotonic() >= deadline:
            raise TimeoutError
        yield briefing._history_json(bytes.fromhex(line.decode('ascii')).decode('utf-8'))


def corrections(raw, path, deadline):
    data, sep, rest = raw.partition(b'flag\n')
    if not sep or not data.startswith(b'correction\n'):
        raise ValueError('Missing inventory')
    journal = voids.read_journal(path)
    if journal['invalid'] or journal.get('abandons') or journal.get('abandon_problems'):
        raise ValueError('Uncertain correction family')
    found = {}
    for comment in _records(data[len(b'correction\n'):], deadline):
        comment = direct._clean(comment, direct.COMMENT_COLUMNS)
        payload = voids.correction_payload(comment)
        if not payload or payload['binding']['task'] != comment['issue_id']:
            raise ValueError('Unreadable correction')
        key = payload['operation_id']
        if key in found or key not in journal['entries']:
            raise ValueError('Unpaired correction')
        found[key] = comment
    if found.keys() != journal['entries'].keys():
        raise ValueError('Missing correction')
    return rest, journal, found


def query(db, journal, integrated, quoted):
    """Check corrected events by id, even if their parent has changed.

    For a verification the integrated set needs closed tasks too. Its native
    comment inputs are the revert and record-void ledgers, not ordinary prose.
    """
    bindings = [v['payload']['binding'] for v in journal['entries'].values()]
    if not bindings and not integrated:
        return ''
    d = '`%s`' % db
    tasks, events = [], []
    if bindings:
        tasks.append(f"SELECT id AS issue_id FROM {d}.issues WHERE id IN ({quoted({b['task'] for b in bindings})})")
        events.append('x.issue_id IN (%s)' % quoted({b['event_id'] for b in bindings}))
    if integrated:
        targets = f"SELECT issue_id FROM {d}.labels WHERE label LIKE 'integrated:%'"
        tasks.append(targets)
        events.append(f"x.depends_on_issue_id IN ({targets})")
    event = direct._json_object(('id', 'issue_type', 'title', 'description', 'created_at', 'created_by'), 'i')
    # A corrected event is selected by id, so repeated parent edges already
    # repeat its id. Verification selects by parent. Join any further parent
    # even when it is outside the integrated set, without a scan per event.
    extra = other = ''
    if integrated:
        extra = ", 'other_parent', y.id"
        other = (f"LEFT JOIN {d}.dependencies y ON y.issue_id=x.issue_id "
                 "AND y.type='parent-child' AND y.id<>x.id ")
    statement = (
        f"SELECT HEX(CAST(JSON_OBJECT('id', i.id, 'issue_type', i.issue_type, 'labels', "
        f"(SELECT JSON_ARRAYAGG(label) FROM {d}.labels WHERE issue_id=i.id)) AS CHAR)) AS owner "
        f"FROM {d}.issues i JOIN (SELECT DISTINCT issue_id FROM ({' UNION '.join(tasks)}) ids) s ON s.issue_id=i.id;\n"
        f"SELECT HEX(CAST(JSON_OBJECT('event', {event}, 'parent', x.depends_on_issue_id{extra}) AS CHAR)) AS fact "
        f"FROM {d}.issues i JOIN {d}.dependencies x ON i.id=x.issue_id {other}WHERE i.issue_type='event' "
        f"AND x.type='parent-child' AND ({' OR '.join(events)});\n")
    if integrated:
        comment = direct._json_object(direct.COMMENT_COLUMNS, 'c')
        statement += (
            f"SELECT HEX(CAST({comment} AS CHAR)) AS ledger FROM {d}.comments c "
            f"WHERE c.issue_id IN ({targets}) AND (c.text LIKE 'Kind: integration-revert-%' "
            "OR c.text LIKE 'Kind: record-void-%');\n")
    return statement


def merge(raw, rows, journal, corrections, integrated, deadline):
    if not corrections and not integrated:
        if raw.strip():
            raise ValueError('Unexpected evidence')
        return
    owners, facts = raw.removeprefix(b'owner\n').split(b'fact\n')
    if not raw.startswith(b'owner\n'):
        raise ValueError('Incomplete native evidence')
    ledger = b''
    if integrated:
        facts, ledger = facts.split(b'ledger\n')
    index = {r['id']: r for r in rows}
    new, seen = set(), set()
    for owner in _records(owners, deadline):
        tid = owner['id']
        if tid in seen or not direct.ISSUE_ID.fullmatch(tid) or owner['issue_type'] == 'event':
            raise ValueError('Invalid evidence owner')
        seen.add(tid)
        if tid not in index:
            owner.update(comments=[], labels=sorted(owner['labels'] or []))
            rows.append(owner)
            index[tid] = owner
            new.add(tid)
    for pair in _records(facts, deadline):
        row, parent = pair['event'], pair['parent']
        rid = row['id']
        if ((integrated and pair['other_parent'] is not None) or rid in seen or parent not in index
                or not direct.ISSUE_ID.fullmatch(rid)):
            raise ValueError('Ambiguous event binding')
        seen.add(rid)
        row['created_at'] = direct._when(row['created_at'])
        row['dependencies'] = [dict(type='parent-child', depends_on_id=parent)]
        if rid in index:
            if index[rid].get('issue_type') != 'event':
                raise ValueError('Conflicting evidence')
            # Keep the full event when it was already read with the task.
            parents = [edge['depends_on_id'] for edge in index[rid].get('dependencies', ())
                       if edge.get('type') == 'parent-child']
            if parents != [parent]:
                raise ValueError('Conflicting event parents')
        else:
            rows.append(row)
            index[rid] = row
    # A linked owner may have arrived without its comments. Add its ledger
    # once, checking ownership against every earlier comment in this snapshot.
    known = {c['id']: c for row in rows for c in row.get('comments', ())}
    for c in _records(ledger, deadline):
        c['created_at'] = direct._when(c['created_at'])
        if c['id'] in known:
            if c != known[c['id']]:
                raise ValueError('Conflicting ledger comment')
            continue
        known[c['id']] = c
        index[c['issue_id']].setdefault('comments', []).append(c)
        new.add(c['issue_id'])
    for c in corrections.values():
        owner = index[c['issue_id']]
        if c['id'] not in known:
            owner.setdefault('comments', []).append(c)
            new.add(c['issue_id'])
        elif known[c['id']] != c:
            raise ValueError('Conflicting correction')
    for tid in new:
        index[tid]['comments'].sort(key=lambda c: (c['created_at'], c['id']))
    if corrections:
        state = voids.context(rows, journal)
        if state['invalid'] or state['incomplete'] or state['entry_reasons']:
            raise ValueError('Ambiguous correction binding')
