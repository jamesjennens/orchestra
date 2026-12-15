"""Phase B to-dos and addressed replies in the installation's owner ledger."""
from datetime import datetime, timezone
import hmac
import json
import re
import secrets

import decision_attest
from http_auth import CAP_COORDINATE, HttpError, canonical_json, conflict, forbidden, invalid, not_found
import owner_ledger as ledger
from owner_facts import COORDINATOR_ROLES, OwnerFacts, actor_identity

KIND = 'owner-to-do-v1'
ID = 'ot-[a-f0-9]{32}'
REPLY_ID = 'or-[a-f0-9]{32}'
HORIZONS = ('now', 'next-office-visit', 'no-rush')
MARKER = 'owner_todos_schema'
EXPECTED = 'owner_todos_expected'
TABLES = {
    'owner_todos': '''(id TEXT PRIMARY KEY, project TEXT NOT NULL, subject TEXT NOT NULL,
        raiser_kind TEXT NOT NULL, raiser_id TEXT NOT NULL, raiser_name TEXT NOT NULL,
        revision INTEGER NOT NULL, horizon INTEGER NOT NULL, due_at TEXT, status TEXT NOT NULL,
        title TEXT NOT NULL, reason TEXT NOT NULL, default_text TEXT NOT NULL, links TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, answer TEXT, answered_by TEXT,
        answered_at TEXT)''',
    'owner_todo_events': '''(seq INTEGER PRIMARY KEY, todo TEXT NOT NULL, revision INTEGER NOT NULL,
        action TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, reason TEXT, delivery_change TEXT,
        UNIQUE(todo, revision))''',
    'owner_todo_versions': '''(project TEXT NOT NULL, kind TEXT NOT NULL, identity TEXT NOT NULL,
        version INTEGER NOT NULL, PRIMARY KEY (kind, identity, project))''',
    'owner_todo_replies': '''(id TEXT PRIMARY KEY, todo TEXT NOT NULL UNIQUE, project TEXT NOT NULL,
        recipient_kind TEXT NOT NULL, recipient_id TEXT NOT NULL, body TEXT NOT NULL,
        created_at TEXT NOT NULL, seen_at TEXT)''',
    'owner_todo_promotions': '''(todo TEXT PRIMARY KEY, statement TEXT NOT NULL UNIQUE)''',
}
INDEXES = (
    "CREATE INDEX owner_todo_subject ON owner_todos(subject,(status='open'),horizon,coalesce(due_at,'~'),id)",
    "CREATE INDEX owner_todo_project ON owner_todos(project,(status='open'),horizon,coalesce(due_at,'~'),id)",
    'CREATE INDEX owner_todo_reply_unseen ON owner_todo_replies(recipient_kind,recipient_id,created_at,id,project)'
    ' WHERE seen_at IS NULL',
)


def ready(store, db, *, create=False):
    if db is None:
        return False
    marker = db.execute('SELECT value FROM meta WHERE key=?', (MARKER,)).fetchone()
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'owner_todo%'")}
    if marker is None:
        if EXPECTED in store.state or tables:
            raise ledger.unavailable()
        if not create:
            return False
        for name, definition in TABLES.items():
            db.execute('CREATE TABLE ' + name + ' ' + definition)
        for sql in INDEXES:
            db.execute(sql)
        db.execute('INSERT INTO meta VALUES (?,1)', (MARKER,))
        db.commit()
        db.execute('BEGIN IMMEDIATE')
    elif marker[0] != 1 or not TABLES.keys() <= tables:
        raise ledger.unavailable()
    if create and EXPECTED not in store.state:
        store.state[EXPECTED] = 1
        try:
            store.save()
        except BaseException:
            store.state.pop(EXPECTED, None)
            raise
    if store.state.get(EXPECTED, 1) != 1:
        raise ledger.unavailable()
    return True


def deadline(value):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or not 1 <= len(value) <= 40 or 'T' not in value:
            raise ValueError()
        timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if timestamp.tzinfo is None:
            raise ValueError()
        return timestamp.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        raise invalid('Supply a due time with its timezone') from None


def meta(row):
    return dict(kind=KIND, id=row['id'], revision=row['revision'], status=row['status'])


def event(db, row, action, actor, reason=None, delivery_change=None):
    seq = db.execute('''INSERT INTO owner_todo_events(todo,revision,action,actor,at,reason,delivery_change)
                        VALUES (?,?,?,?,?,?,?)''',
                     (row['id'], row['revision'], action, actor, row['updated_at'], reason, delivery_change)).lastrowid
    db.executemany('''INSERT INTO owner_todo_versions VALUES (?,?,?,?)
                      ON CONFLICT (kind,identity,project) DO UPDATE SET version=excluded.version''',
                   ((row['project'], 'subject', row['subject'], seq),
                    (row['project'], row['raiser_kind'], row['raiser_id'], seq)))


def get(db, project, item):
    if db is None:
        return None
    row = db.execute('SELECT * FROM owner_todos WHERE id=? AND project=?', (item, project)).fetchone()
    return dict(row) if row else None


def reply_pointer(row):
    base = '/v1/projects/%s/owner-replies' % row['project']
    return dict(id=row['id'], note=row['id'], kind='owner-reply', project=row['project'],
                created_at=row['created_at'], links={'read': '/v1/me/notes',
                                                     'seen': '%s/%s/seen' % (base, row['id'])})


def party(principal):
    return ('account' if principal.via == 'session' else 'agent', actor_identity(principal))


class OwnerTodos(OwnerFacts):
    def __init__(self, service, *, reply_projects_within=None):
        """``reply_projects_within`` (kittrial-5bb.207 rc-207r4 F1): a wait pass's own project set. The unread
        replies are read within it, BEFORE the 50-reply limit, so a reply outside it never takes one of the 50."""
        super().__init__(service)
        self.reply_projects_within = None if reply_projects_within is None else frozenset(reply_projects_within)

    def eligible_subject(self, db, project, subject):
        self.check_subject(project, subject)
        if self.role(project, subject) != 'owner' and self.steward(db, project, subject) is None:
            raise not_found()

    def target_eligible(self, kind, identity, project):
        if not self.active(project):
            return False
        if kind == 'account':
            return self.enabled(identity) and self.role(project, identity) in COORDINATOR_ROLES
        if kind == 'agent':
            return decision_attest.authority(identity, project, self.service.state) == 'agent-coordinator'
        if kind == 'host':
            from host_notes import OWNER_TODOS_SCOPE, read_enrollment, Refusal
            manager = getattr(self.service, 'host_notes_manager', None)
            if manager is not None:
                try:
                    return identity in read_enrollment(manager.root, OWNER_TODOS_SCOPE)['grants'].get(project, {})
                except Refusal:
                    return False
        return False

    def add(self, principal, project, key, payload):
        with self.store.lock:
            self.member(principal, project, CAP_COORDINATE)
            return self._add(project, party(principal), self.writer(principal)[1], key, payload)

    def _add(self, project, raiser, name, key, payload):
        ledger.fields(payload, required=('subject_id', 'title', 'reason', 'default_text', 'horizon'),
                      optional=('due_at', 'links'))
        subject = ledger.identifier(payload['subject_id'])
        if payload['horizon'] not in HORIZONS:
            raise invalid('Choose now, next-office-visit, or no-rush')
        wanted = dict(subject=subject, title=ledger.text(payload['title'], 100),
                      reason=ledger.text(payload['reason'], 280), default_text=ledger.text(payload['default_text'], 160),
                      horizon=HORIZONS.index(payload['horizon']), due_at=deadline(payload.get('due_at')),
                      links=canonical_json(ledger.links(payload.get('links', []))))
        identity, digest = self._operation(raiser, project, key, 'add', wanted)
        with ledger.transaction(self.store, write=True, initialize=True) as db:
            self.eligible_subject(db, project, subject)
            ready(self.store, db, create=True)
            old = ledger.replay(db, identity, digest)
            if old is not None:
                return 200, old
            now = self.now()
            row = dict(wanted, project=project, id='ot-' + secrets.token_hex(16), revision=1,
                       status='open', raiser_kind=raiser[0], raiser_id=raiser[1], raiser_name=name,
                       created_at=now, updated_at=now)
            db.execute('INSERT INTO owner_todos (' + ','.join(row) + ') VALUES ('
                       + ','.join('?' for _ in row) + ')', tuple(row.values()))
            event(db, row, 'add', raiser[1])
            output = meta(row)
            ledger.remember(db, identity, digest, output, now)
            return 201, output

    @staticmethod
    def _operation(raiser, project, key, action, payload):
        from http_auth import request_hash
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{8,128}', key):
            raise invalid('Send an operation key and reuse it for an exact retry')
        return request_hash(['owner-todos', raiser, key]), request_hash([project, action, payload])

    def audience(self, db, principal, project, row, moment):
        if row is None:
            raise not_found()
        person = principal.via == 'session' and principal.user_id == row['subject']
        named = self.steward(db, project, row['subject'])
        steward = principal.via == 'session' and named is not None and named['steward'] == principal.user_id
        raiser = party(principal) == (row['raiser_kind'], row['raiser_id'])
        if not person:
            if not (steward or raiser):
                raise not_found()
            try:
                self.member(principal, project, CAP_COORDINATE, moment=moment)
            except HttpError as error:
                if error.status == 403:
                    raise not_found() from None
                raise
        return person, steward, raiser

    def change_todo(self, principal, project, item, action, key, payload):
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, moment=moment)
            required = {
                'answer': ('answer',), 'close': ('reason',), 'cancel': ('reason',), 'reopen': ('reason',),
                'promote': ('type', 'statement'),
                'reassign': ('recipient_kind', 'recipient_id', 'reason'),
            }[action]
            ledger.fields(payload, required=('expected_revision', *required),
                          optional=('links',) if action == 'promote' else ())
            identity, digest = self._operation(party(principal), project, key, [item, action], payload)
            with ledger.transaction(self.store, write=True) as db:
                row = get(db, project, item) if ready(self.store, db) else None
                subject, steward, _raiser = self.audience(db, principal, project, row, moment)
                if ((action == 'answer' and not subject) or (action == 'promote' and not (subject or steward))
                        or (action == 'reassign' and not steward)):
                    raise forbidden('This person cannot take that owner to-do action')
                if action == 'promote':
                    self.eligible_subject(db, project, row['subject'])
                old = ledger.replay(db, identity, digest)
                if old is not None:
                    return 200, old
                self._expected(row, payload['expected_revision'])
                now = self.now()
                row.update(revision=row['revision'] + 1, updated_at=now)
                reason = ledger.text(payload['reason'], 160) if 'reason' in payload else None
                output = delivery_change = None
                if action == 'answer':
                    if row['status'] != 'open':
                        raise conflict('Only an open to-do accepts an answer')
                    answer = ledger.text(payload['answer'], 240)
                    row.update(status='answered', answer=answer, answered_by=principal.user_id, answered_at=now)
                    db.execute('INSERT INTO owner_todo_replies VALUES (?,?,?,?,?,?,?,NULL)',
                               ('or-' + secrets.token_hex(16), item, project, row['raiser_kind'],
                                row['raiser_id'], answer, now))
                elif action == 'promote':
                    if row['status'] not in ('answered', 'closed') or not row['answer']:
                        raise conflict('An answer is required for promotion')
                    if db.execute('SELECT 1 FROM owner_todo_promotions WHERE todo=?', (item,)).fetchone():
                        raise conflict('This answer already has a statement')
                    body = ledger.statement_fields(dict(payload, stated_on=row['answered_at'][:10]))
                    statement = ledger.insert(db, (project, row['subject']), body, self.writer(principal), now)
                    db.execute('INSERT INTO owner_todo_promotions VALUES (?,?)', (item, statement['id']))
                    ledger.advance(db, subject=row['subject'], public=False)
                    output = ledger.metadata(statement)
                elif action == 'reassign':
                    note = db.execute('SELECT * FROM owner_todo_replies WHERE todo=?', (item,)).fetchone()
                    kind, user = payload['recipient_kind'], ledger.identifier(payload['recipient_id'])
                    if not note or note['seen_at'] or self.target_eligible(note['recipient_kind'], note['recipient_id'], project):
                        raise conflict('Only a pending reply can be reassigned')
                    if kind not in ('account', 'agent') or not self.target_eligible(kind, user, project):
                        raise invalid('Choose an eligible project coordinator as recipient')
                    delivery_change = canonical_json([[note['recipient_kind'], note['recipient_id']], [kind, user]])
                    db.execute('UPDATE owner_todo_replies SET recipient_kind=?,recipient_id=? WHERE id=?',
                               (kind, user, note['id']))
                elif action == 'reopen':
                    if row['status'] not in ('closed', 'cancelled') or row['answer']:
                        raise conflict('Only an archived to-do without an answer can be reopened')
                    row['status'] = 'open'
                else:
                    allowed = ('open', 'answered') if action == 'close' else ('open',)
                    if row['status'] not in allowed:
                        raise conflict('This to-do is already archived')
                    row['status'] = 'closed' if action == 'close' else 'cancelled'
                db.execute('''UPDATE owner_todos SET revision=:revision, updated_at=:updated_at,status=:status,
                           answer=:answer,answered_by=:answered_by,answered_at=:answered_at WHERE id=:id''', row)
                event(db, row, action, actor_identity(principal), reason, delivery_change)
                result = output if output is not None else meta(row)
                ledger.remember(db, identity, digest, result, now)
                return (201 if output is not None else 200), result

    def dto_todo(self, row, reply, statement, links):
        result = dict(**meta(row), **{k: row[k] for k in ('project', 'subject', 'title', 'reason', 'default_text',
                       'due_at', 'created_at', 'updated_at', 'answer', 'answered_by', 'answered_at')},
                      raiser={'kind': row['raiser_kind'], 'id': row['raiser_id'], 'name': row['raiser_name']},
                      horizon=HORIZONS[row['horizon']],
                      overdue=bool(row['status'] == 'open' and row['due_at'] and row['due_at'] < self.now()),
                      links=[link for link in ledger.decode(row['links']) if links(link['project_id'])],
                      statement_id=statement)
        if reply is not None:
            result['delivery'] = ('seen' if reply['seen_at'] else 'unread' if self.target_eligible(
                reply['recipient_kind'], reply['recipient_id'], row['project']) else 'pending')
        return result

    def get_todo(self, principal, project, item):
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, moment=moment)
            with ledger.transaction(self.store) as db:
                row = get(db, project, item) if ready(self.store, db) else None
                self.audience(db, principal, project, row, moment)
                reply = db.execute('SELECT * FROM owner_todo_replies WHERE todo=?', (item,)).fetchone()
                linked = db.execute('SELECT statement FROM owner_todo_promotions WHERE todo=?', (item,)).fetchone()
            return self.dto_todo(row, reply, linked[0] if linked else None, self.link_reader(principal, moment))

    def own_projects(self, principal):
        return {project for project, members in self.service.state['memberships'].items()
                if principal.user_id in members and self.active(project)}

    def list_todos(self, principal, project, filters):
        from http_service import make_cursor, read_cursor

        with self.store.lock:
            moment = self.service._expiry_now()
            self.service._refresh_authority(principal, moment=moment)
            if project is None and principal.via != 'session':
                raise forbidden('Sign in as a person to read your owner to-dos')
            if project is not None:
                self.member(principal, project, moment=moment)
            ledger.fields(filters, required=(), optional=('status', 'limit', 'cursor'))
            mode = filters.get('status', 'open')
            size = filters.get('limit', '20')
            if mode not in ('open', 'archive') or not re.fullmatch(r'[0-9]{1,2}', size) or not 1 <= int(size) <= 50:
                raise invalid('Choose open or archive and a limit from 1 to 50')
            limit = int(size)
            key = self.service.state['cursor_key']
            scope = 'owner-todos/' + (project or 'me')
            options = dict(status=mode, limit=limit, reader=actor_identity(principal))
            with ledger.transaction(self.store) as db:
                if not ready(self.store, db):
                    return {'items': [], 'next_cursor': None}
                if project is None:
                    projects = self.own_projects(principal)
                    options['projects'] = sorted(projects)
                    db.create_function('todo_project', 1, lambda pid: int(pid in projects))
                    audience = 't.subject=? AND todo_project(t.project)=1'
                    args = (principal.user_id,)
                    version = db.execute('''SELECT coalesce(max(version),0) FROM owner_todo_versions
                                            WHERE kind='subject' AND identity=? AND todo_project(project)=1''',
                                         args).fetchone()[0]
                else:
                    role = self.role(project, principal.user_id)
                    own = principal.user_id if principal.via == 'session' else ''
                    try:
                        self.member(principal, project, CAP_COORDINATE, moment=moment)
                        coordinated = True
                    except HttpError as error:
                        if error.status != 403:
                            raise
                        coordinated = False
                    grants = (db.execute('SELECT subject,grant_id FROM owner_stewards WHERE project=? AND steward=?'
                                         ' ORDER BY subject', (project, own)).fetchall() if coordinated and own else [])
                    options.update(role=role, coordinated=coordinated, grants=[list(row) for row in grants])
                    subjects = {row['subject'] for row in grants}
                    db.create_function('todo_steward', 1, lambda subject: int(subject in subjects))
                    audience = ('t.project=? AND (t.subject=? OR todo_steward(t.subject)=1'
                                ' OR (? AND t.raiser_kind=? AND t.raiser_id=?))')
                    args = (project, own, int(coordinated), *party(principal))
                    version = db.execute('''SELECT coalesce(max(version),0) FROM owner_todo_versions
                                            WHERE project=? AND ((kind='subject'
                                              AND (identity=? OR todo_steward(identity)=1))
                                              OR (? AND kind=? AND identity=?))''', args).fetchone()[0]
                # Cursor signatures authenticate the visible payload. Use a separate, scoped
                # tag for the version so the installation-wide sequence stays private.
                version_tag = hmac.digest(
                    key.encode('utf-8'),
                    canonical_json(['owner-todos-version-v1', scope, options, version]).encode('utf-8'),
                    'sha256').hex()
                cursor = read_cursor(principal, scope, options, filters.get('cursor'), key=key)['x']
                if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 4 or cursor[0] != version_tag):
                    raise conflict('Owner to-dos changed; start the list again')
                date_key = "coalesce(t.due_at,'~')"
                clause = "(t.status='open')=" + ('1' if mode == 'open' else '0')
                seek = ' AND (t.horizon,' + date_key + ',t.id)>(?,?,?)' if cursor else ''
                rows = db.execute('SELECT t.*, r.recipient_kind,r.recipient_id,r.seen_at,p.statement'
                                  ' FROM owner_todos t LEFT JOIN owner_todo_replies r ON r.todo=t.id'
                                  ' LEFT JOIN owner_todo_promotions p ON p.todo=t.id WHERE ' + audience
                                  + ' AND ' + clause + seek + ' ORDER BY t.horizon,' + date_key + ',t.id LIMIT ?',
                                  (*args, *(cursor[1:] if cursor else ()), limit + 1)).fetchall()
            link_reader = self.link_reader(principal, moment)
            items = []
            used = 1024
            for row in rows[:limit]:
                view = self.dto_todo(row, row if row['recipient_id'] else None, row['statement'], link_reader)
                used += len(json.dumps(view, ensure_ascii=False).encode()) + 2
                if used > ledger.MAX_PAGE_BYTES:
                    break
                items.append(view)
            more = None
            if items and len(rows) > len(items):
                last = rows[len(items) - 1]
                more = make_cursor(principal, scope, options, 0,
                                   [version_tag, last['horizon'], last['due_at'] or '~', last['id']], key=key)
            return {'items': items, 'next_cursor': more}

    def reply_projects(self, principal, moment):
        pid_set = self.own_projects(principal)
        if principal.via == 'credential':
            agent = self.service.state['agents'].get(principal.agent_id, {})
            pid_set.intersection_update(agent.get('projects', []))
        allowed = set()
        for pid in pid_set:
            try:
                self.member(principal, pid, CAP_COORDINATE, moment=moment)
            except HttpError as error:
                if error.status not in (403, 404):
                    raise
            else:
                allowed.add(pid)
        return allowed

    @staticmethod
    def _reply_rows(db, recipient, projects, *, body=False):
        if not projects:
            return []
        db.create_function('owner_reply_project', 1, lambda project: int(project in projects))
        columns = 'id,project,created_at,todo,body' if body else 'id,project,created_at'
        return db.execute('SELECT ' + columns + ''' FROM owner_todo_replies WHERE recipient_kind=?
                          AND recipient_id=? AND seen_at IS NULL AND owner_reply_project(project)=1
                          ORDER BY created_at DESC,id DESC LIMIT 50''', recipient).fetchall()

    def read_replies(self, principal, *, pointers=False, project=None):
        if EXPECTED not in self.store.state or principal is None:
            return []
        if principal.via == 'credential' and not principal.agent_id:
            return []
        with self.store.lock:
            moment = self.service._expiry_now()
            self.service._refresh_authority(principal, moment=moment)
            projects = self.reply_projects(principal, moment)
            if project is not None:
                projects.intersection_update((project,))
            if self.reply_projects_within is not None:
                projects.intersection_update(self.reply_projects_within)
            if not projects:
                return []
            with ledger.transaction(self.store) as db:
                rows = self._reply_rows(db, party(principal), projects, body=not pointers) if ready(self.store, db) else []
            if pointers:
                return [reply_pointer(row) for row in rows]
            return [dict(reply_pointer(row), body=row['body'], todo_id=row['todo']) for row in rows]

    def seen(self, principal, project, item, payload):
        ledger.fields(payload, required=())
        with self.store.lock:
            self.member(principal, project)
            try:
                self.member(principal, project, CAP_COORDINATE)
            except HttpError as error:
                if error.status == 403:
                    raise not_found() from None
                raise
            return self._seen(project, item, party(principal))

    def _seen(self, project, item, identity):
        with ledger.transaction(self.store, write=True) as db:
            if not ready(self.store, db):
                raise not_found()
            row = db.execute('''SELECT * FROM owner_todo_replies WHERE id=? AND project=? AND
                             recipient_kind=? AND recipient_id=?''', (item, project, *identity)).fetchone()
            if row is None:
                raise not_found()
            seen_at = row['seen_at'] or self.now()
            if not row['seen_at']:
                db.execute('UPDATE owner_todo_replies SET seen_at=? WHERE id=?', (seen_at, item))
            return {'id': item, 'seen_at': seen_at}

    def host_effect(self, project, principal, payload):
        from waiting import digest

        if not self.active(project):
            raise not_found()
        op = payload['operation']
        identity = ('host', principal)
        if op == 'add':
            return self._add(project, identity, principal, payload['request_id'], payload['body'])[1]
        if op == 'seen':
            return self._seen(project, payload['note'], identity)
        with ledger.transaction(self.store) as db:
            rows = self._reply_rows(db, identity, {project}, body=op == 'inbox') if ready(self.store, db) else []
        if op == 'inbox':
            return {'items': [dict(reply_pointer(r), body=r['body'], todo_id=r['todo']) for r in rows]}
        fingerprint = digest(['host-owner-todo-replies', project, sorted(row['id'] for row in rows)])
        result = {'schema': 'host-owner-todos-wait-v1', 'fingerprint': fingerprint}
        if rows:
            result['owner_replies'] = [reply_pointer(row) for row in rows]
        return result

    def home_attention(self, principal):
        if EXPECTED not in self.store.state:
            return None
        with self.store.lock:
            moment = self.service._expiry_now()
            self.service._refresh_authority(principal, moment=moment)
            projects = self.own_projects(principal)
            reply_projects = self.reply_projects(principal, moment)
            with ledger.transaction(self.store) as db:
                if not ready(self.store, db):
                    return None
                db.create_function('owner_work_project', 1, lambda pid: int(pid in projects))
                count = db.execute('''SELECT count(*) FROM owner_todos WHERE subject=? AND (status='open')=1
                                   AND owner_work_project(project)=1''', (principal.user_id,)).fetchone()[0]
                db.create_function('owner_reply_project', 1, lambda pid: int(pid in reply_projects))
                unread = db.execute('''SELECT count(*) FROM owner_todo_replies WHERE recipient_kind=?
                    AND recipient_id=? AND seen_at IS NULL AND owner_reply_project(project)=1''',
                                    party(principal)).fetchone()[0]
            return dict(open_todos=count, unread_replies=unread) if count or unread else None

    def statement_source(self, principal, project, statement):
        if EXPECTED not in self.store.state or principal.via != 'session':
            return None
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, moment=moment)
            with ledger.transaction(self.store) as db:
                if not ready(self.store, db):
                    return None
                pointer = db.execute('SELECT todo FROM owner_todo_promotions WHERE statement=?', (statement,)).fetchone()
                row = get(db, project, pointer['todo']) if pointer else None
                if row is None:
                    return None
                grant = self.steward(db, project, row['subject'])
                if principal.user_id == row['subject'] or (grant is not None and grant['steward'] == principal.user_id):
                    return row['id']
        return None
