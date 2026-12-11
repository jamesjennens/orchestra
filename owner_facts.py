"""Authorization and projection for the local owner facts and decisions register."""
from collections import namedtuple
import json

from http_auth import (CAP_ACCOUNTS_ADMIN, CAP_COORDINATE, CAP_READ, HttpError,
                       conflict, forbidden, invalid, not_found, now_iso, request_hash)
import owner_ledger as ledger

SCHEMA = 'owner-facts-v1'
COORDINATOR_ROLES = ('coordinator', 'owner')
FILTERS = ('subject_id', 'status', 'type', 'q', 'limit', 'cursor')
HOST_UNAVAILABLE = 'Owner facts are unavailable to this principal in this project'
HostCaller = namedtuple('HostCaller', 'user_id')


def actor_identity(principal):
    if principal.via == 'session':
        return principal.user_id
    return principal.agent_id or principal.credential_id


class OwnerFacts:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def role(self, project, account):
        return self.service.state['memberships'].get(project, {}).get(account)

    def active(self, project):
        saved = self.service.state['projects'].get(project)
        return isinstance(saved, dict) and not saved.get('archived') and not saved.get('pending')

    def enabled(self, account):
        saved = self.service.state['users'].get(account)
        return isinstance(saved, dict) and not saved.get('disabled')

    def member(self, principal, project, capability=CAP_READ, *, moment=None):
        self.service.check_authority(principal, project, capability, moment=moment)
        if not self.active(project):
            raise not_found()
        role = self.role(project, principal.user_id)
        if capability == CAP_COORDINATE:
            if role not in COORDINATOR_ROLES or (principal.via == 'credential' and not principal.agent_id):
                raise forbidden('Owner facts require actual project coordination')
        elif role is None:
            raise not_found()
        return role

    def steward(self, db, project, subject):
        if db is None:
            return None
        grant = ledger.grant(db, project, subject)
        if grant is not None and self.enabled(grant['steward']) \
                and self.role(project, grant['steward']) in COORDINATOR_ROLES:
            return grant
        return None

    def check_subject(self, project, subject):
        if not self.enabled(subject) or self.role(project, subject) is None:
            raise not_found()

    @staticmethod
    def safe_name(label, fallback):
        try:
            return ledger.text(label, 120)
        except HttpError:
            return fallback

    def writer(self, principal):
        actor = actor_identity(principal)
        label = (self.service.state['agents'].get(principal.agent_id, {}).get('name')
                 if principal.agent_id else principal.display_name)
        return actor, self.safe_name(label, actor)

    def now(self):
        return now_iso(self.store.now())

    def provision(self, principal, payload):
        with self.store.lock:
            self.service.check_authority(principal, None, CAP_ACCOUNTS_ADMIN)
            ledger.fields(payload, required=('project_id', 'subject_id', 'steward_id', 'enabled'))
            project, subject, steward = (ledger.identifier(payload[k])
                                         for k in ('project_id', 'subject_id', 'steward_id'))
            enabled = payload['enabled']
            if type(enabled) is not bool or steward == subject:
                raise invalid('Specify a distinct steward and an enabled boolean')
            if not self.active(project):
                raise not_found()
            if enabled:
                self.check_subject(project, subject)
                if not self.enabled(steward) or self.role(project, steward) not in COORDINATOR_ROLES:
                    raise invalid('Assign stewardship to an active source-project coordinator')
            with ledger.transaction(self.store, write=True, initialize=True) as db:
                return ledger.provision(db, project, subject, steward, enabled, principal.user_id, self.now())

    @staticmethod
    def operation(principal, project, key, action, payload):
        if key is None:
            raise invalid('Send an Idempotency-Key and reuse it for an exact retry')
        return (request_hash([actor_identity(principal), key]),
                request_hash([project, action, payload]))

    def draft(self, principal, project, key, payload):
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, moment=moment)
            ledger.fields(payload, required=('subject_id', 'type', 'stated_on', 'statement'), optional=('links',))
            subject = ledger.identifier(payload['subject_id'])
            own = principal.via == 'session' and principal.user_id == subject
            capability = CAP_READ if own else CAP_COORDINATE
            self.member(principal, project, capability, moment=moment)
            self.check_subject(project, subject)
            body = ledger.statement_fields(payload)
            identity, digest = self.operation(principal, project, key, 'draft', [subject, body])
            with ledger.transaction(self.store, write=True, initialize=True) as db:
                self.member(principal, project, capability, moment=moment)
                old = ledger.replay(db, identity, digest)
                if old is not None:
                    return 200, old
                now = self.now()
                row = ledger.insert(db, (project, subject), body, self.writer(principal), now)
                result = ledger.metadata(row)
                ledger.remember(db, identity, digest, result, now)
                ledger.advance(db, subject=subject, public=False)
                return 201, result

    def _manager(self, db, principal, project, row):
        if row is None or principal.via != 'session':
            raise not_found()
        subject = row['subject']
        self.check_subject(project, subject)
        grant = self.steward(db, project, subject)
        if principal.user_id == subject:
            return None, grant
        if grant is None or principal.user_id != grant['steward']:
            raise not_found()
        return grant, grant

    @staticmethod
    def _expected(row, expected):
        if row['revision'] != ledger.revision(expected):
            raise conflict('Owner statement revision changed; read it again')

    @staticmethod
    def _safety(db, row, inline, caller_steward, active_steward, principal, now):
        if caller_steward is not None and inline is True:
            ledger.record_safety(db, row, caller_steward, principal.user_id, now)
        elif not ledger.safety_reviewed(db, row, active_steward):
            raise forbidden('This exact draft needs the active steward’s safety review')

    def change(self, principal, project, item, action, key, payload):
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, moment=moment)
            required = ['expected_revision']
            optional = []
            if action in ('supersede', 'withdraw'):
                required.append('reason')
            if action == 'supersede':
                required.extend(('successor_id', 'successor_revision'))
            if action in ('publish', 'supersede', 'safety-review'):
                optional.append('safety_confirmed')
            ledger.fields(payload, required=required, optional=optional)
            safety = payload.get('safety_confirmed')
            if 'safety_confirmed' in payload and type(safety) is not bool:
                raise invalid('Use a boolean safety confirmation')
            reason = ledger.text(payload['reason'], 160) if 'reason' in payload else None
            identity, digest = self.operation(principal, project, key, [item, action], payload)
            with ledger.transaction(self.store, write=True) as db:
                row = ledger.get(db, project, item)
                caller_steward, active_steward = self._manager(db, principal, project, row)
                capability = CAP_COORDINATE if caller_steward is not None else CAP_READ
                self.member(principal, project, capability, moment=moment)
                if action == 'safety-review' and (caller_steward is None or safety is not True):
                    raise forbidden('The active steward must confirm the safety review')
                old = ledger.replay(db, identity, digest)
                if old is not None:
                    return old
                self._expected(row, payload['expected_revision'])
                now = self.now()
                actor = principal.user_id
                if action == 'safety-review':
                    if row['status'] != 'draft':
                        raise conflict('Safety review applies to a draft')
                    ledger.record_safety(db, row, caller_steward, actor, now)
                elif action == 'publish':
                    if row['status'] != 'draft':
                        raise conflict('Publication requires a draft')
                    self._safety(db, row, safety, caller_steward, active_steward, principal, now)
                    row = ledger.transition(db, row, 'current', action, actor, now)
                elif action == 'supersede':
                    if row['status'] != 'current':
                        raise conflict('Supersession requires a current statement')
                    successor = ledger.get(db, project, ledger.statement_id(payload['successor_id']))
                    if successor is None or successor['subject'] != row['subject']:
                        raise not_found()
                    self._expected(successor, payload['successor_revision'])
                    if successor['status'] != 'draft' or successor['stated_on'] < row['stated_on']:
                        raise conflict('Use a successor draft dated on or after the current statement')
                    self._safety(db, successor, safety, caller_steward, active_steward, principal, now)
                    ledger.transition(db, successor, 'current', 'publish-successor', actor, now)
                    row = ledger.transition(db, row, 'superseded', action, actor, now,
                                            successor=successor['id'], reason=reason)
                elif action == 'withdraw':
                    if row['status'] not in ('current', 'superseded'):
                        raise conflict('Withdrawal requires a published statement')
                    row = ledger.transition(db, row, 'withdrawn', action, actor, now, reason=reason)
                else:
                    raise not_found()
                result = ledger.metadata(row)
                if action == 'safety-review':
                    result['safety_reviewed'] = True
                else:
                    ledger.advance(db, subject=row['subject'], public=True)
                ledger.remember(db, identity, digest, result, now)
                return result

    def migrate(self, principal, project, key, payload):
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, CAP_COORDINATE, moment=moment)
            if principal.via != 'session':
                raise forbidden('The active steward signs in to import owner statements')
            ledger.fields(payload, required=('dry_run', 'manifest'), optional=('manifest_sha256', 'safety_confirmed'))
            dry = payload['dry_run']
            if type(dry) is not bool:
                raise invalid('Choose dry_run true or false')
            subject, source, sha, rows = ledger.manifest(project, payload['manifest'])
            self.check_subject(project, subject)
            if not dry and (payload.get('manifest_sha256') != sha or payload.get('safety_confirmed') is not True):
                raise invalid('Confirm safety and the manifest digest returned by the dry run')
            identity, digest = (None, None) if dry else self.operation(principal, project, key, 'import', sha)
            with ledger.transaction(self.store, write=not dry) as db:
                grant = self.steward(db, project, subject)
                if grant is None or grant['steward'] != principal.user_id:
                    raise forbidden('Import requires the active steward for this subject and source project')
                self.member(principal, project, CAP_COORDINATE, moment=moment)
                if not dry:
                    old = ledger.replay(db, identity, digest)
                    if old is not None:
                        return old
                now = self.now()
                result = ledger.import_rows(db, project, subject, source, sha, rows, self.writer(principal),
                                            now, dry=dry)
                if not dry:
                    ledger.remember(db, identity, digest, result, now)
                return result

    def read_one(self, principal, project, item):
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, moment=moment)
            with ledger.transaction(self.store) as db:
                row = ledger.get(db, project, item)
                if row is None:
                    raise not_found()
                is_subject = principal.via == 'session' and principal.user_id == row['subject']
                is_recorder = actor_identity(principal) == row['recorded_by']
                grant = self.steward(db, project, row['subject'])
                is_steward = principal.via == 'session' and grant is not None and principal.user_id == grant['steward']
            if not is_subject:
                if row['status'] == 'draft' and not (is_recorder or is_steward):
                    raise not_found()
                try:
                    self.member(principal, project, CAP_COORDINATE, moment=moment)
                except HttpError as error:
                    if error.status == 403:
                        raise not_found() from None
                    raise
            return self.dto(row, self.link_reader(principal, moment))

    def link_reader(self, principal, moment):
        cache = {}

        def can_read(project):
            if project not in cache:
                try:
                    self.member(principal, project, moment=moment)
                except HttpError as error:
                    if error.status not in (403, 404):
                        raise
                    cache[project] = False
                else:
                    cache[project] = True
            return cache[project]
        return can_read

    def dto(self, row, can_read):
        subject = row['subject']
        subject_name = self.safe_name(self.service.state['users'].get(subject, {}).get('display_name'), subject)
        return dict(**ledger.metadata(row), subject_id=subject, subject_name=subject_name, type=row['type'],
                    stated_on=row['stated_on'], statement=row['statement'],
                    superseded_by=row['superseded_by'],
                    recorded_by={'id': row['recorded_by'], 'name': row['recorded_name']},
                    links=[link for link in ledger.decode(row['links']) if can_read(link['project_id'])])

    def read(self, principal, project, filters):
        with self.store.lock:
            moment = self.service._expiry_now()
            if project is None:
                self.service._refresh_authority(principal, moment=moment)
                if principal.via != 'session':
                    raise forbidden('Sign in as a person to read your owner page')
                projects = frozenset(pid for pid in self.service.state['memberships']
                                     if self.active(pid) and self.role(pid, principal.user_id) is not None)
                check = lambda: self.service._refresh_authority(principal, moment=self.service._expiry_now())
            else:
                self.member(principal, project, CAP_COORDINATE, moment=moment)
                projects = None
                check = lambda: self.member(principal, project, CAP_COORDINATE)
            result = self._read(principal, actor_identity(principal), project, filters, projects,
                                self.link_reader(principal, moment))
            check()
            return result

    def host_read(self, project, principal, filters):
        """The private adapter holds its enrollment lock through this projection."""
        with self.store.lock:
            if not self.active(project):
                raise not_found()
            caller = HostCaller('host:' + principal)
            return self._read(caller, caller.user_id, project, filters, None, lambda pid: pid == project)

    def _project_lookup_items(self, rows, link_reader, *, max_bytes, deadline, clock, issues):
        items = []
        size = 0
        for row in rows:
            if deadline is not None and clock() >= deadline:
                issues.add('owner-time-limit')
                break
            item = self.dto(row, link_reader)
            if max_bytes is not None:
                item_size = len(json.dumps(item, ensure_ascii=False).encode('utf-8')) + 2
                if size + item_size > max_bytes:
                    issues.add('owner-byte-limit')
                    break
                size += item_size
            items.append(item)
        return items

    def lookup_read(self, principal, project, *, id_filter=None, subject_id=None, history=False,
                    stated_after=None, stated_before=None, max_rows=ledger.MAX_LOOKUP_ROWS,
                    max_bytes=ledger.MAX_LOOKUP_BYTES, max_seconds=ledger.MAX_LOOKUP_SECONDS,
                    monotonic=None):
        """Verified bounded Phase A lookup reader: one local SQLite transaction, live coordination auth, redacted links."""
        import time as _time
        clock = _time.monotonic if monotonic is None else monotonic
        deadline = None if max_seconds is None else clock() + float(max_seconds)
        with self.store.lock:
            moment = self.service._expiry_now()
            self.member(principal, project, CAP_COORDINATE, moment=moment)
            link_reader = self.link_reader(principal, moment)
            with ledger.transaction(self.store) as db:
                version = ledger.generation(db, 'public')
                rem = None if deadline is None else max(0.0, deadline - clock())
                rows, raw_issues = ledger.lookup_rows(
                    db, id_filter=id_filter, subject_id=subject_id, history=history,
                    stated_after=stated_after, stated_before=stated_before,
                    max_rows=max_rows, max_bytes=max_bytes, max_seconds=rem, monotonic=clock)
            issues = set(raw_issues)
            items = self._project_lookup_items(rows, link_reader, max_bytes=max_bytes,
                                               deadline=deadline, clock=clock, issues=issues)
            self.member(principal, project, CAP_COORDINATE)
            ordered_issues = sorted(issues)
            return {
                'schema': SCHEMA,
                'status': 'partial' if ordered_issues else 'complete',
                'issues': ordered_issues,
                'generation': 'public:%d' % version,
                'items': items,
            }

    def host_lookup_read(self, project, principal, *, id_filter=None, subject_id=None, history=False,
                         stated_after=None, stated_before=None, max_rows=ledger.MAX_LOOKUP_ROWS,
                         max_bytes=ledger.MAX_LOOKUP_BYTES, max_seconds=ledger.MAX_LOOKUP_SECONDS,
                         monotonic=None):
        """Verified bounded Phase A host-adapter lookup reader; links stay within the enrolled project."""
        import time as _time
        clock = _time.monotonic if monotonic is None else monotonic
        deadline = None if max_seconds is None else clock() + float(max_seconds)
        with self.store.lock:
            if not self.active(project):
                raise not_found()
            with ledger.transaction(self.store) as db:
                version = ledger.generation(db, 'public')
                rem = None if deadline is None else max(0.0, deadline - clock())
                rows, raw_issues = ledger.lookup_rows(
                    db, id_filter=id_filter, subject_id=subject_id, history=history,
                    stated_after=stated_after, stated_before=stated_before,
                    max_rows=max_rows, max_bytes=max_bytes, max_seconds=rem, monotonic=clock)
            issues = set(raw_issues)
            items = self._project_lookup_items(rows, lambda pid: pid == project, max_bytes=max_bytes,
                                               deadline=deadline, clock=clock, issues=issues)
            ordered_issues = sorted(issues)
            return {
                'schema': SCHEMA,
                'status': 'partial' if ordered_issues else 'complete',
                'issues': ordered_issues,
                'generation': 'public:%d' % version,
                'items': items,
            }

    def _read(self, principal, actor, project, filters, projects, link_reader):
        from http_service import make_cursor, read_cursor

        query = self.filters(filters, principal.user_id if project is None else None)
        cursor_binding = dict(query, _owner_reader=actor)
        if projects is not None:
            cursor_binding['_projects'] = request_hash(sorted(projects))
        key = self.service.state['cursor_key']
        scope = 'owner-facts/' + (project or 'me')
        cursor = read_cursor(principal, scope, cursor_binding, query['cursor'], key=key)['x']
        audience = 'personal/' + principal.user_id if project is None else 'public'
        with ledger.transaction(self.store) as db:
            version = ledger.generation(db, audience)
            if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 3 or cursor[0] != version):
                raise conflict('Owner facts changed; start the list again')
            rows = ledger.page(db, query, projects=projects, after=cursor[1:] if cursor is not None else None)
        items = []
        size = 1024  # Response wrapper, cursor, whitespace and the last newline.
        for row in rows[:query['limit']]:
            item = self.dto(row, link_reader)
            next_size = len(json.dumps(item, ensure_ascii=False).encode('utf-8')) + 2
            if size + next_size > ledger.MAX_PAGE_BYTES:
                break
            items.append(item)
            size += next_size
        continuation = None
        if items and len(rows) > len(items):
            last = rows[len(items) - 1]
            continuation = make_cursor(principal, scope, cursor_binding, 0,
                                       [version, last['stated_on'], last['id']], key=key)
        return {'schema': SCHEMA, 'items': items, 'next_cursor': continuation}

    @staticmethod
    def filters(filters, own_subject):
        ledger.fields(filters, required=(), optional=FILTERS)
        subject = filters.get('subject_id', own_subject)
        if subject is not None:
            ledger.identifier(subject)
        if own_subject is not None and own_subject != subject:
            raise not_found()
        status = filters.get('status', 'current')
        states = ('current', 'history', 'draft') if own_subject else ('current', 'history')
        if status not in states:
            raise invalid('Select an available owner facts view')
        kind = filters.get('type')
        if kind is not None and kind not in ledger.TYPES:
            raise invalid('Select fact or decision')
        raw_limit = filters.get('limit', '20')
        if not isinstance(raw_limit, str) or not raw_limit.isascii() or not raw_limit.isdecimal() or len(raw_limit) > 2:
            raise invalid('Use a page limit from 1 to 50')
        limit = int(raw_limit)
        if not 1 <= limit <= 50:
            raise invalid('Use a page limit from 1 to 50')
        q = ledger.text(filters['q'], 80) if 'q' in filters else None
        return dict(subject_id=subject, status=status, type=kind, limit=limit, q=q, cursor=filters.get('cursor'))


def parse_host_read(argv):
    import argparse
    from host_notes import Refusal

    class Parser(argparse.ArgumentParser):
        def error(self, message):
            raise Refusal(422, 'Use coordinator owner-facts list with documented filters')

    if any(not isinstance(arg, str) or '\0' in arg for arg in argv):
        raise Refusal(422, 'Invalid host owner facts arguments')
    parser = Parser(add_help=False, allow_abbrev=False)
    parser.add_argument('operation', choices=('list',))
    for name in FILTERS:
        parser.add_argument('--' + name.replace('_', '-'))
    parser.add_argument('--json', action='store_true')
    values = vars(parser.parse_args(argv))
    return {key: values[key] for key in FILTERS if values[key] is not None}
