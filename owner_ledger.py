"""Durable owner records in the backed-up HTTP record sidecar.

The service authority lock encloses effects. Records, immutable events, and operation
receipts share a SQLite transaction and are independent of the expiring HTTP receipts.
"""
from contextlib import closing, contextmanager
import datetime
import re
import secrets
import sqlite3
import stat
import time
import unicodedata

from http_auth import HttpError, canonical_json, conflict, invalid, request_hash
import record_json

KIND = 'owner-statement-v1'
RECORD_ID = r'of-[a-f0-9]{32}'
IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
TYPES = ('fact', 'decision')
PUBLISHED = ('current', 'superseded', 'withdrawn')
MAX_IMPORT_ROWS = 200
MAX_PAGE_BYTES = 65536
MAX_LOOKUP_ROWS = 20000
MAX_LOOKUP_BYTES = 8 * 1024 * 1024
MAX_LOOKUP_SECONDS = 5.0
SCHEMA_MARKER = 'owner_ledger_schema'
REQUIRED_MARKER = 'owner_ledger_expected'
INSTANCE_MARKER = 'owner_ledger_instance'
PENDING_MARKER = 'owner_ledger_pending_instance'
SCHEMA_VERSION = 1
PROHIBITED = re.compile(
    r'\b[a-z][a-z0-9+.-]*:(?=\S)|(?<![\w/])/(?=\S)|(?<!\\)\\\\(?=[^\\\s])'
    r'|\b(?:office[ _-]*(?:door[ _-]*)?(?:code|pin)|client[ _-]*data|personal[ _-]*matters?)\b'
    r'|\b(?:pass(?:word|phrase)|secret|api[ _-]*key|access[ _-]*token|credential)\s*[:=]'
    r'|\bbearer\s+[A-Za-z0-9._~+/-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----'
    r'|\bssh-(?:rsa|ed25519)\s+[A-Za-z0-9+/]+'
    r'|\b(?:gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|sk-(?:proj-)?[A-Za-z0-9_-]{16,})',
    re.IGNORECASE,
)
SCHEMA = {
    'owner_ledger_generation': '(audience TEXT PRIMARY KEY, version INTEGER NOT NULL)',
    'owner_stewards': '''(project TEXT NOT NULL, subject TEXT NOT NULL, steward TEXT NOT NULL,
        grant_id TEXT NOT NULL, PRIMARY KEY (project, subject))''',
    'owner_steward_events': '''(id TEXT PRIMARY KEY, project TEXT NOT NULL, subject TEXT NOT NULL,
        steward TEXT NOT NULL, enabled INTEGER NOT NULL, recorded_by TEXT NOT NULL, recorded_at TEXT NOT NULL)''',
    'owner_statements': '''(id TEXT PRIMARY KEY, subject TEXT NOT NULL, project TEXT NOT NULL,
        revision INTEGER NOT NULL, status TEXT NOT NULL CHECK (status IN ('draft','current','superseded','withdrawn')),
        stated_on TEXT NOT NULL, type TEXT NOT NULL CHECK (type IN ('fact','decision')),
        statement TEXT, search_text TEXT NOT NULL, links TEXT NOT NULL, recorded_by TEXT NOT NULL,
        recorded_name TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, superseded_by TEXT)''',
    'owner_statement_events': '''(id TEXT NOT NULL, revision INTEGER NOT NULL, action TEXT NOT NULL,
        recorded_by TEXT NOT NULL, recorded_at TEXT NOT NULL, snapshot TEXT NOT NULL, reason TEXT,
        PRIMARY KEY (id, revision))''',
    'owner_statement_safety': '''(id TEXT NOT NULL, revision INTEGER NOT NULL, steward_grant TEXT NOT NULL,
        reviewed_by TEXT NOT NULL, reviewed_at TEXT NOT NULL, PRIMARY KEY (id, revision, steward_grant))''',
    'owner_ledger_operations': '''(identity TEXT PRIMARY KEY, digest TEXT NOT NULL,
        result TEXT NOT NULL, recorded_at TEXT NOT NULL)''',
    'owner_statement_imports': '''(project TEXT NOT NULL, source_task TEXT NOT NULL, source_row TEXT NOT NULL,
        digest TEXT NOT NULL, statement_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
        PRIMARY KEY (project, source_task, source_row))''',
}
INDEXES = (
    "CREATE INDEX owner_facts_current ON owner_statements(stated_on DESC, id DESC) WHERE status='current'",
    "CREATE INDEX owner_facts_history ON owner_statements(stated_on DESC, id DESC) WHERE status<>'draft'",
    "CREATE INDEX owner_facts_subject_current ON owner_statements(subject, stated_on DESC, id DESC) WHERE status='current'",
    "CREATE INDEX owner_facts_subject_history ON owner_statements(subject, stated_on DESC, id DESC) WHERE status<>'draft'",
    "CREATE INDEX owner_facts_drafts ON owner_statements(subject, stated_on DESC, id DESC) WHERE status='draft'",
)


def unavailable():
    return HttpError(503, 'owner_ledger_unavailable', 'Owner records are unavailable. Retry with the same key.')


def decode(value):
    try:
        return record_json.loads(value)
    except (TypeError, ValueError):
        raise unavailable() from None


def fields(body, *, required, optional=()):
    if not isinstance(body, dict) or set(required) - body.keys() or body.keys() - set(required) - set(optional):
        raise invalid('Supply the documented owner record fields')
    return body


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise invalid('Supply a valid identifier')
    return value


def statement_id(value):
    if not isinstance(value, str) or not re.fullmatch(RECORD_ID, value):
        raise invalid('Supply a valid owner statement id')
    return value


def revision(value):
    if type(value) is not int or not 1 <= value <= (1 << 31) - 1:
        raise invalid('Supply a positive expected revision')
    return value


def text(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value)
            or PROHIBITED.search(unicodedata.normalize('NFKC', value))):
        raise invalid('Use bounded plain text without excluded or sensitive content')
    return value.strip()


def stated_on(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise invalid('Use a valid stated date in YYYY-MM-DD format')
    try:
        datetime.date(*map(int, value.split('-')))
    except ValueError:
        raise invalid('Use a valid stated date in YYYY-MM-DD format') from None
    return value


def links(links):
    if not isinstance(links, list) or len(links) > 5:
        raise invalid('Supply up to five project/task links')
    seen = set()
    for link in links:
        fields(link, required=('project_id', 'task_id'))
        project = identifier(link['project_id'])
        task = identifier(link['task_id'])
        if not task.startswith(project + '-') or (project, task) in seen:
            raise invalid('Each route must name a distinct task in its named project')
        seen.add((project, task))
    return links


def statement_fields(body):
    if body['type'] not in TYPES:
        raise invalid('Choose fact or decision')
    return dict(type=body['type'], stated_on=stated_on(body['stated_on']),
                statement=text(body['statement'], 320), links=links(body.get('links', [])))


def search_text(value):
    return unicodedata.normalize('NFKC', value).casefold()


@contextmanager
def connection(path):
    """Open the existing owner ledger with the service's durable SQLite policy."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise unavailable()
    uri = path.absolute().as_uri() + '?mode=rw'
    db = sqlite3.connect(uri, timeout=30, isolation_level=None, uri=True)
    with closing(db), db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout = 30000')
        db.execute('PRAGMA journal_mode = WAL')
        db.execute('PRAGMA synchronous = FULL')
        yield db


def _inventory(db):
    metadata = dict(db.execute('SELECT key,value FROM meta WHERE key IN (?,?)',
                               (SCHEMA_MARKER, INSTANCE_MARKER)))
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'owner_%'")}
    return metadata, tables


def _valid_instance(instance):
    return isinstance(instance, str) and re.fullmatch(r'[0-9a-f]{64}', instance) is not None


def _matches(instance, metadata, tables):
    return (metadata.get(SCHEMA_MARKER) == SCHEMA_VERSION
            and metadata.get(INSTANCE_MARKER) == instance and SCHEMA.keys() <= tables)


def _save_binding(store, binding):
    keys = (PENDING_MARKER, REQUIRED_MARKER, INSTANCE_MARKER)
    previous = {key: store.state[key] for key in keys if key in store.state}
    for key in previous:
        del store.state[key]
    store.state.update(binding)
    try:
        store.save()
    except BaseException:
        for key in binding:
            del store.state[key]
        store.state.update(previous)
        raise


@contextmanager
def transaction(store, *, write=False, initialize=False):
    """Open the service sidecar without creating an empty replacement.

    Persist a pending identity, commit the schema with that identity, then bind it
    before the first owner effect. The caller holds the authority lock throughout.
    """
    try:
        with connection(store.records.path) as db:
            deadline = time.monotonic() + 1.0
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            metadata, tables = _inventory(db)
            pending = store.state.get(PENDING_MARKER)
            if REQUIRED_MARKER in store.state or INSTANCE_MARKER in store.state:
                instance = store.state.get(INSTANCE_MARKER)
                if (PENDING_MARKER in store.state or store.state.get(REQUIRED_MARKER) != SCHEMA_VERSION
                        or not _valid_instance(instance) or not _matches(instance, metadata, tables)):
                    raise unavailable()
            else:
                if PENDING_MARKER in store.state and not _valid_instance(pending):
                    raise unavailable()
                if (metadata or tables) and (pending is None or not _matches(pending, metadata, tables)):
                    raise unavailable()
                if not initialize:
                    yield None
                    return
                # Never hold a SQLite writer lock while taking the state-file lock.
                db.commit()
                if pending is None:
                    pending = secrets.token_hex(32)
                    _save_binding(store, {PENDING_MARKER: pending})
                db.execute('BEGIN IMMEDIATE')
                metadata, tables = _inventory(db)
                if not metadata and not tables:
                    for name, definition in SCHEMA.items():
                        db.execute('CREATE TABLE ' + name + ' ' + definition)
                    for index in INDEXES:
                        db.execute(index)
                    db.execute("INSERT INTO owner_ledger_generation VALUES ('public', 0)")
                    db.executemany('INSERT INTO meta(key,value) VALUES (?,?)',
                                   ((SCHEMA_MARKER, SCHEMA_VERSION), (INSTANCE_MARKER, pending)))
                elif not _matches(pending, metadata, tables):
                    raise unavailable()
                db.commit()
                _save_binding(store, {REQUIRED_MARKER: SCHEMA_VERSION, INSTANCE_MARKER: pending})
                db.execute('BEGIN IMMEDIATE')
                if not _matches(pending, *_inventory(db)):
                    raise unavailable()
            yield db
    except (sqlite3.Error, OSError):
        raise unavailable() from None


def grant(db, project, subject):
    return db.execute('SELECT * FROM owner_stewards WHERE project=? AND subject=?',
                      (project, subject)).fetchone()


def provision(db, project, subject, steward, enabled, actor, now):
    current = grant(db, project, subject)
    if current is not None and current['steward'] != steward:
        raise conflict('Revoke the existing steward before assigning a different steward')
    event = None
    if enabled != (current is not None):
        event = secrets.token_hex(16)
        if enabled:
            db.execute('INSERT INTO owner_stewards VALUES (?,?,?,?)', (project, subject, steward, event))
        else:
            db.execute('DELETE FROM owner_stewards WHERE project=? AND subject=?', (project, subject))
        db.execute('INSERT INTO owner_steward_events VALUES (?,?,?,?,?,?,?)',
                   (event, project, subject, steward, enabled, actor, now))
    return dict(project_id=project, subject_id=subject, steward_id=steward, enabled=enabled,
                recorded_by=actor, event_id=event)


def get(db, project, item):
    if db is None:
        return None
    row = db.execute('SELECT * FROM owner_statements WHERE id=? AND project=?', (item, project)).fetchone()
    return dict(row) if row is not None else None


def metadata(row):
    return {**{k: row[k] for k in ('id', 'revision', 'status')}, 'kind': KIND}


def insert(db, address, body, actor, now, *, record=None, status='draft', successor=None, reason=None):
    project, subject = address
    actor_id, actor_name = actor
    row = dict(id=record or new_id(), project=project, subject=subject, revision=1, status=status,
               stated_on=body['stated_on'], type=body['type'], statement=body['statement'],
               search_text=search_text(body['statement'] or ''), links=canonical_json(body['links']),
               recorded_by=actor_id, recorded_name=actor_name, created_at=now, updated_at=now,
               superseded_by=successor)
    columns = ','.join(row)
    placeholders = ','.join('?' for _ in row)
    db.execute('INSERT INTO owner_statements (' + columns + ') VALUES (' + placeholders + ')', tuple(row.values()))
    event(db, row, 'draft' if status == 'draft' else 'import', actor_id, now, reason)
    return row


def new_id():
    return 'of-' + secrets.token_hex(16)


def event(db, row, action, actor, now, reason=None):
    snapshot = {key: value for key, value in row.items() if key != 'search_text'}
    db.execute('INSERT INTO owner_statement_events VALUES (?,?,?,?,?,?,?)',
               (row['id'], row['revision'], action, actor, now, canonical_json(snapshot), reason))


def transition(db, row, status, action, actor, now, *, successor=None, reason=None):
    row = dict(row, revision=row['revision'] + 1, status=status, updated_at=now,
               superseded_by=successor or row['superseded_by'])
    if status == 'withdrawn':
        row.update(statement=None, search_text='', links='[]')
    db.execute('''UPDATE owner_statements SET revision=:revision, status=:status, updated_at=:updated_at,
               superseded_by=:superseded_by, statement=:statement, search_text=:search_text, links=:links
               WHERE id=:id''', row)
    event(db, row, action, actor, now, reason)
    return row


def record_safety(db, row, steward, actor, now):
    db.execute('INSERT OR IGNORE INTO owner_statement_safety VALUES (?,?,?,?,?)',
               (row['id'], row['revision'], steward['grant_id'], actor, now))


def safety_reviewed(db, row, steward):
    return steward is not None and db.execute(
        'SELECT 1 FROM owner_statement_safety WHERE id=? AND revision=? AND steward_grant=?',
        (row['id'], row['revision'], steward['grant_id'])).fetchone() is not None


def replay(db, identity, digest):
    row = db.execute('SELECT digest,result FROM owner_ledger_operations WHERE identity=?', (identity,)).fetchone()
    if row is None:
        return None
    if row['digest'] != digest:
        raise conflict('Idempotency key already used for a different owner record request')
    return decode(row['result'])


def remember(db, identity, digest, result, now):
    db.execute('INSERT INTO owner_ledger_operations VALUES (?,?,?,?)',
               (identity, digest, canonical_json(result), now))


def advance(db, *, subject, public):
    db.execute("""INSERT INTO owner_ledger_generation VALUES (?,1)
               ON CONFLICT(audience) DO UPDATE SET version=version+1""", ('personal/' + subject,))
    if public:
        db.execute("UPDATE owner_ledger_generation SET version=version+1 WHERE audience='public'")


def generation(db, audience):
    if db is None:
        return 0
    found = db.execute('SELECT version FROM owner_ledger_generation WHERE audience=?', (audience,)).fetchone()
    if found is None:
        if audience == 'public':
            raise unavailable()
        return 0
    return found[0]


def page(db, query, *, projects, after):
    if db is None:
        return []
    status = {'current': "status='current'", 'history': "status<>'draft'", 'draft': "status='draft'"}
    conditions = [status[query['status']]]
    params = []
    for key, column in (('subject_id', 'subject'), ('type', 'type')):
        if query.get(key):
            conditions.append(column + '=?')
            params.append(query[key])
    if projects is not None:
        db.create_function('owner_readable_project', 1, lambda project: int(project in projects))
        conditions.append('owner_readable_project(project)=1')
    if query.get('q'):
        conditions.append('instr(search_text, ?) > 0')
        params.append(search_text(query['q']))
    if after:
        conditions.append('(stated_on, id) < (?,?)')
        params.extend(after)
    return db.execute('SELECT * FROM owner_statements WHERE ' + ' AND '.join(conditions)
                      + ' ORDER BY stated_on DESC, id DESC LIMIT ?', (*params, query['limit'] + 1)).fetchall()


def lookup_rows(db, *, id_filter=None, subject_id=None, history=False, stated_after=None, stated_before=None,
                max_rows=MAX_LOOKUP_ROWS, max_bytes=MAX_LOOKUP_BYTES, max_seconds=MAX_LOOKUP_SECONDS, monotonic=None):
    """Single bounded indexed read for project lookup; drafts are never returned."""
    if db is None:
        return [], []
    clock = time.monotonic if monotonic is None else monotonic
    deadline = None if max_seconds is None else clock() + float(max_seconds)
    conditions = ["status<>'draft'"] if history else ["status='current'"]
    params = []
    if id_filter is not None:
        conditions.append('id=?')
        params.append(id_filter)
    if subject_id is not None:
        conditions.append('subject=?')
        params.append(subject_id)
    if stated_after is not None:
        conditions.append('stated_on>=?')
        params.append(stated_after[:10])
    if stated_before is not None:
        conditions.append('stated_on<=?')
        params.append(stated_before[:10])
    cursor = db.execute('SELECT * FROM owner_statements WHERE ' + ' AND '.join(conditions)
                        + ' ORDER BY stated_on DESC, id DESC LIMIT ?', (*params, max_rows + 1))
    rows = []
    issues = set()
    total_bytes = 0
    for row in cursor:
        if deadline is not None and clock() >= deadline:
            issues.add('owner-time-limit')
            break
        if len(rows) >= max_rows:
            issues.add('owner-row-limit')
            break
        if max_bytes is not None:
            est = (len(str(row['id'] or '')) + len(str(row['statement'] or '').encode('utf-8'))
                   + len(str(row['links'] or '').encode('utf-8')) + 160)
            if rows and total_bytes + est > max_bytes:
                issues.add('owner-byte-limit')
                break
            total_bytes += est
        rows.append(row)
    return rows, sorted(issues)


def manifest(project, raw):
    fields(raw, required=('schema_version', 'source_task', 'subject_id', 'rows'))
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise invalid('Use owner import manifest schema 1')
    source = identifier(raw['source_task'])
    if not source.startswith(project + '-'):
        raise invalid('The import register belongs to the source project')
    subject = identifier(raw['subject_id'])
    if not isinstance(raw['rows'], list) or not 1 <= len(raw['rows']) <= MAX_IMPORT_ROWS:
        raise invalid('Send 1..200 reviewed rows per import batch')
    rows = {}
    for index, row in enumerate(raw['rows'], 1):
        try:
            fields(row, required=('source_row', 'type', 'stated_on', 'status'),
                   optional=('statement', 'links', 'superseded_by', 'reason'))
            key = identifier(row['source_row'])
            if PROHIBITED.search(key):
                raise invalid('Use an opaque source row id')
            status = row['status']
            if status not in PUBLISHED:
                raise invalid('Invalid status')
            if status == 'withdrawn':
                if row.get('statement') is not None or row.get('links') or 'superseded_by' in row:
                    raise invalid('Withdrawn manifest rows carry no searchable content')
                payload = statement_fields(dict(row, statement='Withdrawn.', links=[]))
                payload['statement'] = None
            else:
                payload = statement_fields(dict(row, statement=row.get('statement')))
            if status == 'superseded':
                successor = identifier(row.get('superseded_by'))
            elif 'superseded_by' in row:
                raise invalid('Only superseded rows name a successor')
            else:
                successor = None
            reason = None if status == 'current' and 'reason' not in row else text(row.get('reason'), 160)
            if key in rows:
                raise invalid('Duplicate source row')
        except HttpError:
            raise invalid('Invalid or duplicate owner import row %d' % index) from None
        rows[key] = dict(payload, status=status, successor=successor, reason=reason)
    return subject, source, request_hash(raw), rows


def import_rows(db, project, subject, source, manifest_sha256, rows, actor, now, *, dry):
    existing = {}
    if db is not None:
        keys = ','.join('?' for _ in rows)
        existing = {r['source_row']: r for r in db.execute(
            'SELECT * FROM owner_statement_imports WHERE project=? AND source_task=? AND source_row IN (' + keys + ')',
            (project, source, *rows))}
    identities = {}
    for key, row in rows.items():
        if key in existing:
            receipt = existing[key]
            if receipt['digest'] != request_hash([subject, row]):
                raise conflict('A source row already exists with different reviewed content')
            identities[key] = receipt['statement_id']
        else:
            identities[key] = new_id()

    # A batch is self-contained for new successors. Already imported successors may
    # be repeated verbatim or referred to by source id in a subsequent batch.
    for key, row in rows.items():
        seen = {key}
        successor = row['successor']
        while successor is not None:
            if successor in seen:
                raise invalid('The manifest has a supersession cycle')
            seen.add(successor)
            if successor not in rows:
                prior = None if db is None else db.execute(
                    'SELECT statement_id FROM owner_statement_imports WHERE project=? AND source_task=? AND source_row=?',
                    (project, source, successor)).fetchone()
                target = None if prior is None else get(db, project, prior[0])
                if target is None or target['subject'] != subject or target['stated_on'] < row['stated_on']:
                    raise invalid('A superseded row requires a known successor for the same subject')
                identities[successor] = target['id']
                break
            next_row = rows[successor]
            if next_row['stated_on'] < row['stated_on']:
                raise invalid('A successor cannot predate its predecessor')
            row = next_row
            successor = row['successor']

    created = len(rows) - len(existing)
    if not dry and created:
        for key, row in rows.items():
            if key in existing:
                continue
            insert(db, (project, subject), row, actor, now, record=identities[key], status=row['status'],
                   successor=identities.get(row['successor']), reason=row['reason'])
            db.execute('INSERT INTO owner_statement_imports VALUES (?,?,?,?,?,?)',
                       (project, source, key, request_hash([subject, row]), identities[key], manifest_sha256))
        advance(db, subject=subject, public=True)
    return dict(manifest_sha256=manifest_sha256, created=created, existing=len(existing), dry_run=dry)
