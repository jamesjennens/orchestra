#!/usr/bin/env python3
"""Strict, in-process stand-in for ``endpoint.py`` used by the round-3 probe.

It speaks the same stdin/stdout JSON envelope as ``endpoint.py`` and imports the
*checkout under test* for every canonical rule, so the same script can be pointed at
two revisions and will apply each revision's own canonical validation:

* the ``endpoint.py`` transport rules (forbidden raw file flags, action routing,
  ``@attachment:`` transport) are reproduced verbatim;
* ``checkpoint``/``review``/``history`` run the checkout's real
  ``briefing.execute``/``work.execute``/``briefing.history_page`` against an
  in-process canonical row store, so field-set, transition and history-page limits
  are the real ones;
* when the checkout also ships ``http_authority`` (the revision under test), the
  live-authority re-validation and durable operation journal run exactly as the
  deployed endpoint runs them. A checkout without that module behaves like the
  endpoint it ships (no boundary), which is what makes the probe able to reproduce
  the pre-fix findings.

The canonical effect is emulated (a JSON row store), not a real Beads database; the
probe documents that boundary in its report.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('strict_canonical_endpoint.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import inspect
import json
import os
from pathlib import Path

CODE_DIR = Path(os.environ.get('STRICT_ENDPOINT_CODE_DIR') or
                Path(__file__).resolve().parents[1]).resolve()
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

ALLOWED = {'list', 'show', 'ready', 'search', 'count', 'create', 'update', 'close',
           'reopen', 'comments', 'dep', 'state', 'lint'}
FORBIDDEN = {'--directory', '-C', '--db', '--repo', '--global', '--actor', '--author',
             '--profile', '--graph', '--config', '--metadata'}
FILE_FLAGS = {'--body-file', '--design-file', '--file', '-f'}

try:  # the revision under test may not ship the shared boundary yet
    import http_authority
except ImportError:  # pragma: no cover - only the pre-fix revision
    http_authority = None


def load(path):
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return {'rows': [], 'seq': 0, 'comments': 0, 'journal': {}}


def save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(state), encoding='utf-8')
    temporary.replace(path)


class Canonical:
    """Emulated ``bd`` over one JSON file; enforces the real transport rules."""

    def __init__(self, root, project, actor=None):
        self.root = Path(root)
        self.project = project
        # The native author of a comment is the acting actor, as with bd --actor.
        self.actor = actor
        self.state_path = self.root / 'canonical.json'
        self.path = self.root / project
        self.path.mkdir(parents=True, exist_ok=True)

    def rows(self):
        return load(self.state_path)['rows']

    def _mutate(self, change):
        state = load(self.state_path)
        result = change(state)
        save(self.state_path, state)
        return result

    def _row(self, state, task):
        for row in state['rows']:
            if row.get('id') == task:
                return row
        raise ValueError('task not found')

    def bd(self, argv, *, enforce=True):
        """Run one emulated bd command; returns (returncode, stdout, stderr).

        ``enforce`` mirrors ``endpoint.py``: the contributor interface rules apply to
        the caller-supplied ``bd`` action only; the internal ``run`` closure the
        canonical workflow modules use (``export``, ``comments add``, ``update``) is
        not re-filtered.
        """
        if not argv:
            raise ValueError('Expected argument list')
        command, rest = argv[0], argv[1:]
        if enforce:
            if command in FORBIDDEN or any(a.split('=', 1)[0] in FORBIDDEN for a in argv):
                raise ValueError('Connection/identity/file configuration flags are operator-only')
            if command not in ALLOWED:
                raise ValueError('Command is outside the contributor interface')
        if command == 'create':
            def option(flag, default):
                return rest[rest.index(flag) + 1] if flag in rest and rest.index(flag) + 1 < len(rest) else default
            title = option('--title', rest[0] if rest else '')
            description = option('--description', '')
            if '--body-file' in rest:
                source = Path(rest[rest.index('--body-file') + 1])
                description = source.read_text(encoding='utf-8') if source.exists() else ''
            labels = [label for label in option('--labels', '').split(',') if label]
            issue_type = option('--type', 'task')
            # As bd 1.2.2 refuses a title (measured, kittrial-5bb.185): exit 1, the sentence on standard error.
            if not title:
                return 1, '', 'Error: validation failed for issue : title is required\n'
            if len(title) > 500:
                return 1, '', 'Error: validation failed for issue : title must be 500 characters or less (got %d)\n' % len(title)
            # bd stores priority as a number and defaults to 2 (kittrial-5bb.183).
            priority = option('--priority', '2')
            if '--dry-run' in rest:
                # bd's own preflight (the record core runs it before a real create): no row.
                return 0, json.dumps({'dry_run': True}), ''

            parent = option('--parent', None)
            assignee = option('--assignee', None)
            if parent is not None and not any(r.get('id') == parent for r in self.rows()):
                # As bd refuses a create under a parent it cannot find (create-child's preflight sees it).
                return 1, '', 'Error: parent issue %s not found\n' % parent

            def change(state):
                state['seq'] += 1
                task_id = 'kittrial-5bb.%d' % state['seq']
                state['rows'].append({
                    'id': task_id, 'title': title, 'description': description, 'status': 'open',
                    'assignee': assignee, 'issue_type': issue_type, 'comments': [],
                    'priority': int(priority),
                    'labels': labels, 'created_at': '2026-01-01T00:00:00Z',
                    # kittrial-5bb.434: a child records its parent as bd does, a parent-child dependency.
                    'dependencies': [{'issue_id': task_id, 'depends_on_id': parent, 'type': 'parent-child'}]
                    if parent is not None else [],
                    # As bd does: the row says under which actor it was made.
                    'created_by': self.actor or 'emulated',
                })
                return task_id
            task_id = self._mutate(change)
            row = next(r for r in self.rows() if r['id'] == task_id)
            return 0, json.dumps(row), ''
        if command == 'list':
            listed = self.rows()
            for index, token in enumerate(rest):
                if token == '--label':
                    listed = [row for row in listed if rest[index + 1] in (row.get('labels') or [])]
                elif token == '--label-any':
                    wanted = rest[index + 1].split(',')
                    listed = [row for row in listed if any(label in (row.get('labels') or []) for label in wanted)]
                elif token == '--id':
                    listed = [row for row in listed if row.get('id') in rest[index + 1].split(',')]
            return 0, json.dumps(listed), ''
        if command == 'show':
            ids = [token for token in rest if not token.startswith('--')]
            if '--include-comments' in rest or len(ids) > 1:
                # The record modules' form: several ids, rows with their comments.
                found = [r for r in self.rows() if r['id'] in ids]
                if not found:
                    return 1, '', 'no issues found matching the provided IDs'
                return 0, json.dumps(found), ''
            row = next((r for r in self.rows() if r['id'] == (rest[0] if rest else '')), None)
            if row is None:
                # As bd 1.2.2 answers a show of a row it cannot find (measured, kittrial-5bb.185).
                return 1, json.dumps({'error': 'no issues found matching the provided IDs', 'schema_version': 1}, indent=2) + '\n', \
                    'Error fetching %s: no issue found matching "%s"\n' % ((rest[0] if rest else ''), (rest[0] if rest else ''))
            return 0, json.dumps(row), ''
        if command == 'close':
            task = rest[0] if rest else ''

            def change(state):
                row = self._row(state, task)
                row['status'] = 'closed'
                return row
            return 0, json.dumps(self._mutate(change)), ''
        if command == 'export':
            text = '\n'.join(json.dumps(r) for r in self.rows()) + ('\n' if self.rows() else '')
            return 0, text, ''
        if command == 'update':
            task = rest[0] if rest else ''
            if '--claim' in rest:
                # bd's own claim, as bd 1.2.2 answers it (measured, kittrial-5bb.187): for the
                # actor of the command; refused when the row is somebody else's or is not open.
                held = next((r for r in self.rows() if r['id'] == task), None)
                if held is not None:
                    if held.get('assignee') and held['assignee'] != self.actor:
                        return 1, '', 'Error claiming %s: issue already claimed by %s\n' % (task, held['assignee'])
                    if held.get('status') not in ('open', 'in_progress'):
                        return 1, '', 'Error claiming %s: issue not claimable: status %s\n' % (task, held.get('status'))

                    def claimed(state):
                        row = self._row(state, task)
                        row['assignee'], row['status'] = self.actor, 'in_progress'
                        return row
                    return 0, json.dumps([self._mutate(claimed)]), ''
            if '--title' in rest and rest.index('--title') + 1 < len(rest):
                # As bd 1.2.2 (measured, kittrial-5bb.185): an empty title is refused in bd's JSON
                # form; one over 500 characters is refused by the DATABASE, a bare sentence.
                wanted = rest[rest.index('--title') + 1]
                if not wanted:
                    return 1, json.dumps({'error': 'title cannot be empty', 'schema_version': 1}, indent=2) + '\n', ''
                if len(wanted) > 500:
                    return 1, '', "%s' is too large for column 'title'\n" % wanted
            if not [token for token in rest[1:] if token != '--json']:
                # As bd 1.2.2 does (measured, kittrial-5bb.181): an update that names no
                # change is answered with these words and exit 0, and nothing is written.
                return 0, 'No updates specified\n', ''

            def change(state):
                row = self._row(state, task)
                index = 1
                while index < len(rest):
                    flag = rest[index]
                    if flag in ('--remove-label', '--add-label'):
                        label = rest[index + 1]
                        labels = [item for item in row.setdefault('labels', []) if item != label]
                        row['labels'] = labels + ([label] if flag == '--add-label' else [])
                        index += 2
                        continue
                    if flag in ('--status', '--assignee', '--title', '--description', '--priority'):
                        if index + 1 >= len(rest):
                            raise ValueError('Missing value for %s' % flag)
                        if flag == '--priority':
                            # bd stores priority as a number, not the text of one.
                            try:
                                row['priority'] = int(rest[index + 1])
                            except ValueError:
                                raise ValueError('priority must be a whole number') from None
                        else:
                            row[flag[2:].replace('-', '_')] = rest[index + 1]
                        index += 2
                        continue
                    if flag == '--body-file':
                        if index + 1 >= len(rest):
                            raise ValueError('Missing value for %s' % flag)
                        source = Path(rest[index + 1])
                        text = source.read_text(encoding='utf-8') if source.exists() else ''
                        if not text.strip():
                            # As bd 1.2.2 does: an empty body file is refused.
                            raise ValueError('empty description from stdin/file requires --allow-empty-description')
                        row['description'] = text
                        index += 2
                        continue
                    if flag == '--json':
                        index += 1
                        continue
                    index += 1
                if row.get('status') == 'in_progress':
                    row['status'] = 'in_progress'
                return row
            row = self._mutate(change)
            return 0, json.dumps(row), ''
        if command == 'comments':
            if rest[:1] != ['add'] and len(rest) >= 1:
                # `bd comments TASK --json`: the task's comments, as bd prints them.
                row = next((r for r in self.rows() if r['id'] == rest[0]), None)
                if row is None:
                    return 2, '', 'task not found'
                return 0, json.dumps(row.get('comments') or []), ''
            if rest[:1] != ['add'] or len(rest) < 3:
                return 2, '', 'unsupported comments form'
            task, text = rest[1], rest[2]
            # As bd, and as the guard in dispatch() takes it: an attached file is the comment, also beside a
            # positional text. Its bytes as they are: read_text would make a newline of a lone carriage return.
            at = next((i for i, token in enumerate(rest[:-1]) if i > 1 and token in ('--file', '-f')), None)
            if at is not None:
                text = Path(rest[at + 1]).read_bytes().decode('utf-8')

            def change(state):
                row = self._row(state, task)
                state['comments'] += 1
                comment = {'id': str(state['comments']), 'author': self.actor or 'emulated',
                           'created_at': '2026-01-01T00:00:%02dZ' % (state['comments'] % 60),
                           'text': text}
                row.setdefault('comments', []).append(comment)
                return comment['id']
            comment_id = self._mutate(change)
            return 0, json.dumps({'id': comment_id}), ''
        raise ValueError('unsupported bd command %r' % command)

    def run(self, argv):
        code, stdout, stderr = self.bd(argv, enforce=False)
        if code:
            raise ValueError(stderr or stdout)
        return stdout


def materialize(args, attachments, tmp):
    """``endpoint.py``'s @attachment substitution, verbatim in behaviour."""
    final = []
    for index, value in enumerate(args):
        if not isinstance(value, str) or '\0' in value:
            raise ValueError('Expected argument list')
        if value.split('=', 1)[0] in FILE_FLAGS:
            raise ValueError('Use client attachment transport; raw server file paths '
                             'are not accepted')
        if value.startswith('@attachment:'):
            key = value.partition(':')[2]
            item = attachments.get(key)
            if not isinstance(item, dict) or item.get('flag') not in FILE_FLAGS or \
                    not isinstance(item.get('text'), str):
                raise ValueError('Invalid attachment')
            if item['flag'] == '--body-file' and not item['text'].strip():   # as endpoint.py refuses it
                raise ValueError('An attached description is empty; send an empty value inline to clear it')
            destination = Path(tmp) / ('%d.txt' % index)
            destination.write_bytes(item['text'].encode('utf-8'))      # one text on every platform
            final.extend([item['flag'], str(destination)])
        else:
            final.append(value)
    return final


def configured_operators(root):
    """The operator list, by the kit's one reader of it, as ``endpoint.py`` reads it (kittrial-x6yr)."""
    import admin
    try:
        return admin.operators(root)
    except RecursionError as error:
        # Nested too deeply, so damaged. This try can go when the kit's own reader raises that class (kittrial-lmf4).
        raise admin.ConfigurationUnreadable(str(error)) from None


def configured_verifiers(root):
    """The verifier list, by the kit's one reader of it (kittrial-x6yr)."""
    from admin import verifiers
    return verifiers(root)


def party_owners(path):
    """A lazy reader of the project's actor -> principal map, as ``endpoint.party_owner_loader`` is."""
    def load():
        import sessions
        return sessions.owners(path)
    return load


def configuration_fault(root, error):
    """Whether ``error`` is a failure to read the server's own configuration file, as ``endpoint.py`` marks it."""
    import admin
    unreadable = getattr(admin, 'ConfigurationUnreadable', None)
    return (unreadable is not None and isinstance(error, unreadable)) or (
        isinstance(error, OSError) and not isinstance(error, TimeoutError)
        and str(getattr(error, 'filename', '') or '') == str(root / 'deployment.private.json'))


def envelope(code, stdout='', stderr='', **extra):
    payload = {'returncode': code, 'stdout': stdout, 'stderr': stderr}
    payload.update(extra)
    return payload


def dispatch(canonical, request, tmp, run=None):
    action = request.get('action')
    args = request.get('args') or []
    attachments = request.get('attachments') or {}
    actor = request.get('actor', '')
    project = request['project']
    run = canonical.run if run is None else run
    if not isinstance(args, list):
        raise ValueError('Expected argument list')
    if action == 'bd':
        if not args or args[0] not in ALLOWED:
            raise ValueError('Command is outside the contributor interface')
        # endpoint.py's refusal of a machine record sent as a comment (kittrial-x6yr), before its text is in any file.
        from reserved_comments import check_raw_request, comment_target, operator_only_in_args, raw_file_flag_in_args
        try:
            from reserved_comments import attachment_value_refusal
        except ImportError:                    # a revision that predates it (kittrial-5bb.517) refuses nothing by it
            def attachment_value_refusal(args, attachments):
                return None
        try:
            from reserved_comments import unclear_words
        except ImportError:                    # a revision that predates it (kittrial-rtuv) asks for the flags first
            unclear_words = None
        # First its refusals of words and flags, in its order and words: a flag that takes the attachment as its value
        # hides the text from the check of the text.
        if unclear_words is None and operator_only_in_args(args) is not None:
            raise ValueError('Connection/identity/file configuration flags are operator-only')
        unclear = (unclear_words(args, attachments) if unclear_words else None) or attachment_value_refusal(args, attachments)
        if unclear is not None:
            raise ValueError('Refusing %s: %s. Nothing was written.' % (args[0], unclear))
        flag = operator_only_in_args(args)
        if flag is not None:
            raise ValueError('Connection/identity/file configuration flags are operator-only' + (
                '' if flag not in FILE_FLAGS | {'--reason-file'} else
                '. A path is not read on the server: give a reason as text, --reason=TEXT, and let the client '
                'send a file with --body-file, --design-file or --file. Nothing was written.'))
        if raw_file_flag_in_args(args) is not None:
            raise ValueError('Use client attachment transport; raw server file paths are not accepted')
        check_raw_request(args, attachments, actor=actor or '', task=comment_target(args))
        final = materialize(args, attachments, tmp)
        code, stdout, stderr = canonical.bd(final)
        # endpoint.py's reading of a refusal bd makes before it writes (kittrial-5bb.185).
        import bd_refusals
        refused = bd_refusals.refusal(code, stdout, stderr)
        if refused is not None:
            return bd_refusals.envelope(*refused)
        return envelope(code, stdout, stderr)
    if action == 'checkpoint':
        from briefing import execute as briefing_execute
        if len(args) != 2 or not args[1].startswith('@attachment:'):
            raise ValueError('Use checkpoint TASK --file checkpoint.json')
        items = {k: dict(v, path=str(Path(tmp) / k)) for k, v in attachments.items()}
        output = briefing_execute(canonical.root, canonical.path, project, actor, 'checkpoint',
                                  args, items, run)
        return envelope(0, output)
    if action in ('brief', 'history'):
        from briefing import execute as briefing_execute
        items = {k: dict(v, path=str(Path(tmp) / k)) for k, v in attachments.items()}
        options = {}
        if 'operators' in inspect.signature(briefing_execute).parameters:
            options['operators'] = configured_operators(canonical.root)
        output = briefing_execute(canonical.root, canonical.path, project, actor, action,
                                  args, items, run, **options)
        return envelope(0, output)
    if action == 'review':
        from work import execute as work_execute
        items = {k: dict(v, path=str(Path(tmp) / k)) for k, v in attachments.items()}
        # endpoint.py supplies the per-installation review_workflow_writes switch from
        # the deployment configuration; mirror that here so the HTTP binding tests can
        # reach the new record shapes (kittrial-5bb.110 item 9). A revision that
        # predates the switch keeps its old behaviour.
        options = {}
        parameters = inspect.signature(work_execute).parameters
        if 'operators' in parameters:
            options['operators'] = configured_operators(canonical.root)
        try:
            from admin import review_workflow_writes
            review_writes = review_workflow_writes(canonical.root)
        except ImportError:
            review_writes = None
        if 'review_writes' in parameters:
            options['review_writes'] = review_writes
        if 'ci_gate' in parameters:
            from admin import ci_gate_config
            options['ci_gate'] = ci_gate_config(canonical.path)
        if 'owners' in parameters:
            options['owners'] = party_owners(canonical.path)
        result = work_execute(canonical.path, actor, 'review', args, items, run, **options)
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action in ('work', 'handoff'):
        from work import execute as work_execute
        items = {k: dict(v, path=str(Path(tmp) / k)) for k, v in attachments.items()}
        options = {}
        if 'operators' in inspect.signature(work_execute).parameters:
            options['operators'] = configured_operators(canonical.root)
        if action == 'work' and 'comment_authority' in inspect.signature(work_execute).parameters:
            from briefing import comment_author_allowed
            state = None
            config = getattr(canonical, 'authority_config', None)
            if config is not None:
                from http_authority import read_state, AuthorityDenied
                try:
                    state = read_state(config.store)
                except AuthorityDenied:
                    pass
            options['comment_authority'] = lambda author: comment_author_allowed(
                author, authority=state, project=project)
        result = work_execute(canonical.path, actor, action, args, items, run, **options)
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action == 'docs' and args == ['project']:
        from onboarding import PROJECT_LIMIT, read_document
        return envelope(0, read_document(canonical.path, 'ONBOARDING.md', PROJECT_LIMIT))
    if action == 'setup-status':
        # endpoint.py's read-only setup-status action (kittrial-5bb.118).
        try:
            from admin import project_setup_status
        except ImportError:  # a revision that predates the action
            raise ValueError('Unknown action')
        if args:
            raise ValueError('Use setup-status without arguments')
        return envelope(0, json.dumps(project_setup_status(canonical.root, project, canonical.path)) + '\n')
    if action == 'anchors':
        # endpoint.py's read-only anchors action (kittrial-5bb.71): the anchors among
        # the given task ids (bd show --include-comments there), or the snapshot.
        try:
            from reserved_comments import ANCHOR_READ_IDS_MAX, record_anchor_ids
        except ImportError:  # a revision that predates the action
            raise ValueError('Unknown action')
        if len(args) > ANCHOR_READ_IDS_MAX or len(set(args)) != len(args):
            raise ValueError('anchors takes no arguments, or at most %d distinct task ids'
                             % ANCHOR_READ_IDS_MAX)
        rows = [json.loads(line) for line in run(['export', '--all']).split('\n') if line.strip()]
        if args:
            rows = [row for row in rows if row.get('id') in args]
        return envelope(0, json.dumps({'schema_version': 1, 'anchors': record_anchor_ids(rows)}) + '\n')
    if action == 'lifecycle':
        from lifecycle import apply_native
        payload = json.loads(args[0]) if args and isinstance(args[0], str) else None
        options = {}
        if 'ci_gate' in inspect.signature(apply_native).parameters:
            # As endpoint.py does (kittrial-2lqz). The project folder holds the task files the evidence is
            # checked against; the operator list and the session registry decide an override. An older revision
            # keeps its old call.
            from admin import ci_gate_config, review_workflow_writes
            options['operators'] = configured_operators(canonical.root)
            options['owners'] = party_owners(canonical.path)
            options['journal'] = canonical.path
            options['ci_gate'] = ci_gate_config(canonical.path)
            options['review_writes'] = review_workflow_writes(canonical.root)
        result = apply_native(payload, actor, run, **options)
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action == 'web-switches':
        # endpoint.py's read of the installation switches (kittrial-5bb.434).
        try:
            from admin import installation_switches
        except ImportError:  # a revision that predates the read
            raise ValueError('Unknown action')
        return envelope(0, json.dumps({'schema_version': 1, 'items': installation_switches(canonical.root)},
                                      ensure_ascii=False) + '\n')
    if action == 'coordinate':
        from coordination import apply_native as coordinate
        payload = json.loads(args[0]) if args and isinstance(args[0], str) else None
        result = coordinate(payload, actor, run, canonical.path)
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action == 'delegation':
        # endpoint.py's delegation action (kittrial-5bb.407) over the emulated rows: a read for
        # any member; grant, narrow and revoke only for a person owner's own web session.
        import delegations
        # A name of its own: an `import http_authority` here would make the name local to
        # dispatch and unbind the module-level one the records branch below uses.
        try:
            import http_authority as delegation_authority
        except ImportError:
            delegation_authority = None
        operators = configured_operators(canonical.root)
        authority = request.get('authority') if isinstance(request.get('authority'), dict) else {}

        def refused(status, message):
            return envelope(2, stderr=message + '\n', delegation_status=status)
        if delegation_authority is None or canonical.authority_config is None:
            return refused(403, 'Verified web authority required in this project')
        operation = args[0] if args else None
        if operation == 'list':
            if not delegation_authority.verified_web_authority(request, canonical.authority_config,
                                                         delegation_authority.CAP_READ, project):
                return refused(403, 'Verified read authority required in this project')
            state = delegation_authority.read_state(canonical.authority_config.store)
            listed = json.loads(run(['list', '--label', delegations.LABEL, '--all', '--limit', '0', '--json']) or '[]')
            ids = [str(row['id']) for row in listed if isinstance(row, dict) and row.get('id')][:200]
            shown = json.loads(run(['show', *ids, '--json', '--include-comments']) or '[]') if ids else []
            items = delegations.listing(shown, project, state, canonical.path, operators, None)
            agents = delegations.coverage(state, project, items)
            names = {}
            for ident in {a['agent'] for a in agents} | {x for item in items if item['delegation']
                                                         for x in (item['delegation']['grantee'], item['delegation']['account']) if x}:
                record = (state.get('agents') or {}).get(ident) or (state.get('users') or {}).get(ident)
                label = (record.get('name') or record.get('display_name')) if isinstance(record, dict) else None
                if label:
                    names[ident] = label
            return envelope(0, json.dumps({'schema_version': 1, 'project': project, 'items': items,
                                           'granted_agents': agents, 'names': names, 'listed': len(ids),
                                           'omitted': max(0, len(listed) - len(ids))}, ensure_ascii=False) + '\n')
        if operation not in ('grant', 'narrow', 'revoke') or len(args) != 2:
            return refused(422, 'Use delegation list, or grant|narrow|revoke with one JSON payload. Nothing was written.')
        try:
            payload = json.loads(args[1])
            delegations.validate_request(payload)
        except ValueError as error:
            return refused(422, '%s. Nothing was written.' % error)
        if payload['action'] != operation or payload['operation_id'] != request.get('operation_id'):
            return refused(422, 'The payload does not match the request. Nothing was written.')
        if not delegation_authority.verified_web_authority(request, canonical.authority_config,
                                                     delegation_authority.CAP_PROJECT_ADMIN, project):
            return refused(403, 'Only a person owner of this project records a delegation. Nothing was written.')
        user_id = authority.get('user_id')
        if authority.get('via') != 'session' or actor != user_id or not delegations.ACCOUNT.fullmatch(str(user_id)):
            return refused(403, 'A delegation is recorded by a person owner signed in to the web; an agent or worker '
                                'credential cannot record one. Nothing was written.')
        state = delegation_authority.read_state(canonical.authority_config.store)
        if ((state.get('memberships') or {}).get(project) or {}).get(user_id) != 'owner':
            return refused(403, 'Only a person owner of this project records a delegation. Nothing was written.')
        try:
            result = delegations.apply(payload, project=project, journal=canonical.path, run=run, recorded_by=actor,
                                       via='session', account=actor, at=delegation_authority.server_time())
        except delegations.DelegationRefusal as error:
            return refused(error.status, str(error))
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action == 'trace':
        # endpoint.py's trace read (kittrial-5bb.425) over the emulated rows.
        try:
            import trace_read
        except ImportError:  # a revision that predates the trace read
            raise ValueError('Unknown action')
        rows = [json.loads(line) for line in run(['export', '--all']).split('\n') if line.strip()]
        members = None
        if canonical.authority_config is not None and http_authority is not None:
            members = (http_authority.read_state(canonical.authority_config.store).get('memberships') or {}).get(project) or {}
        # kittrial-5bb.449: the web service's --readable is taken off. One shared row store cannot tell one project's
        # rows from another's, so here every token into another project reads not-visible; the real endpoint
        # resolves them (tests/test_qualified_pointers.py, natively).
        args = trace_read.split_readable(list(args))[0] if hasattr(trace_read, 'split_readable') else args
        result = trace_read.answer(rows, project, trace_read.parse_options(args),
                                   operators=configured_operators(canonical.root),
                                   verifiers=configured_verifiers(canonical.root), members=members,
                                   governance=trace_read.read_governance(rows, canonical.path, project))
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action in ('ref', 'capability'):
        # endpoint.py's reference catalog (kittrial-5bb.66) and capability index
        # (kittrial-5bb.67) reads and writes over the emulated rows.
        try:
            import reference_records
            records = reference_records if action == 'ref' else __import__('capability_records')
        except ImportError:  # a revision that predates the catalog
            raise ValueError('Unknown action')
        operators = configured_operators(canonical.root)
        verifiers = configured_verifiers(canonical.root)
        launched = canonical.authority_config is not None
        by_service = launched and canonical.require_authority
        base_writes = reference_records.CONTRIBUTOR_OPERATIONS + ('verify',) if action == 'ref' else records.WRITE_COMMANDS
        http_writes = getattr(records, 'HTTP_WRITE_COMMANDS', ()) if by_service else ()
        writes = base_writes + http_writes
        if not args or args[0] not in writes:
            rows = [json.loads(line) for line in run(['export', '--all']).split('\n') if line.strip()]

            def ref_run(argv):
                if argv[0] == 'export':
                    return ''.join(json.dumps(row) + '\n' for row in rows)
                if argv[0] == 'list':
                    listed = rows
                    for index, token in enumerate(argv):
                        if token == '--label':
                            listed = [row for row in listed if argv[index + 1] in (row.get('labels') or [])]
                        elif token == '--label-any':
                            wanted = argv[index + 1].split(',')
                            listed = [row for row in listed
                                      if any(label in (row.get('labels') or []) for label in wanted)]
                        elif token == '--id':
                            listed = [row for row in listed if row.get('id') in argv[index + 1].split(',')]
                    return json.dumps([{key: value for key, value in row.items() if key != 'comments'}
                                       for row in listed])
                if argv[0] == 'show':
                    ids = [token for token in argv[1:] if not token.startswith('--')]
                    found = [row for row in rows if row.get('id') in ids]
                    if not found:
                        raise ValueError('no issues found matching the provided IDs')
                    return json.dumps(found)
                raise ValueError('unsupported native read')
            if action == 'ref' and args[:1] == ['design']:
                # endpoint.py's design page read (kittrial-5bb.418).
                rest = [token for token in args[1:] if token != '--json']
                revision = int(rest[2]) if len(rest) == 3 and rest[1] == '--revision' else None
                try:
                    rows_of_key = reference_records.read_key_rows(ref_run, 'design.' + rest[0])
                    result = reference_records.design_page(rows_of_key, rest[0], canonical.path, operators,
                                                           verifiers, revision)
                except ValueError:
                    raise ValueError('Design not found') from None
            elif action == 'ref':
                result = records.read(args, ref_run, operators, web_service=launched, verifiers=verifiers)
            else:
                result = records.read(args, ref_run, operators, verifiers=verifiers, journal=canonical.path,
                                      web_service=launched)
            return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')

        class RecordsRefusal(ValueError):
            def __init__(self, status, message):
                super().__init__(message)
                self.status = status

        coordinator = args[0] in http_writes
        user_id = None
        party_check = None
        try:
            if by_service and http_authority is not None:
                authority = request.get('authority') if isinstance(request.get('authority'), dict) else {}
                user_id = authority.get('user_id') if isinstance(authority.get('user_id'), str) else None
                needed = http_authority.CAP_COORDINATE if coordinator else http_authority.CAP_RECORDS
                if not http_authority.verified_web_authority(request, canonical.authority_config, needed, project):
                    raise RecordsRefusal(403, 'Verified web authority required in this project')
                state = http_authority.read_state(canonical.authority_config.store)
                role = ((state.get('memberships') or {}).get(project) or {}).get(user_id) if user_id else None
                if coordinator:
                    if role not in ('owner', 'coordinator'):
                        raise RecordsRefusal(
                            403,
                            'Record coordination requires project membership as an owner or coordinator; '
                            'a superuser without project membership must add themselves to the project first.')
                elif role not in ('contributor', 'coordinator', 'owner'):
                    raise RecordsRefusal(
                        403,
                        'Record mutations require project membership; '
                        'a superuser without project membership must add themselves to the project first.')
                if coordinator:
                    from admin import coordinator_rules as configured_coordinator_rules
                    rules = configured_coordinator_rules(canonical.root)

                    kind = 'references' if action == 'ref' else 'capabilities'

                    def _party_check(proposer, decision_id=None):
                        live = http_authority.read_state(canonical.authority_config.store)
                        by_agent = authority.get('via') == 'credential'
                        if by_agent:
                            # endpoint.py's rule (kittrial-5bb.407): an agent accepts or verifies
                            # only within a live, person-rooted delegation, which also lifts the
                            # own-party refusal.
                            import delegations
                            if not isinstance(decision_id, str) or not decision_id:
                                raise RecordsRefusal(
                                    403, 'An agent accepts or verifies a record only within a delegation: name '
                                         'the delegation decision as decision_id. Nothing was written.')
                            try:
                                delegations.check_acceptance(
                                    delegations.read_issue(run, decision_id), project=project, state=live,
                                    journal=canonical.path, agent=actor.split('/', 1)[0], kind=kind,
                                    operators=operators, owners=None)
                            except delegations.DelegationRefusal as error:
                                raise RecordsRefusal(error.status, '%s. Nothing was written.' % error) from None
                            _missing = not (isinstance(proposer, str) and proposer)
                            _head = actor.split('/', 1)[0] if isinstance(actor, str) else None
                            _own = (isinstance(proposer, str) and bool(proposer)
                                      and isinstance(_head, str)
                                      and proposer.split('/', 1)[0] == _head)
                            # Base order (endpoint.py): no-proposer and own-draft
                            # refuse before approval_by_another_party is read.
                            if _missing:
                                raise RecordsRefusal(403, 'This draft has no recorded proposer, so no delegation '
                                                          'can admit it.')
                            if _own:
                                raise RecordsRefusal(403, 'An agent never accepts or verifies a draft it wrote '
                                                          'itself, whatever its delegation says.')
                            import record_acceptance as _shared_accept
                            _s_seen = (live.get('settings_seen')
                                       if isinstance(live.get('settings_seen'), dict) else {})
                            _s_by_another = bool(
                                _s_seen.get('approval_by_another_party')
                                or authority.get('approval_by_another_party')
                                or rules.get('independent_approval'))
                            if not _s_by_another:
                                return
                            _s_caller = set(http_authority.actor_parties(live, actor, project))
                            if user_id:
                                _s_caller.add(user_id)
                            _s_draft = (set(http_authority.actor_parties(live, proposer, project))
                                        if isinstance(proposer, str) and proposer else set())
                            # _missing/_own are refused above, so decide's defaults
                            # (proposer_known True, own_draft False) carry the
                            # same values (notes tidy-up).
                            _may, _reason = _shared_accept.decide(
                                can_coordinate=True,
                                approval_by_another_party=_s_by_another,
                                waiting=True, by_agent=True, agent_head=_head,
                                delegation_covers_kind=True,
                                delegation_missing=False,
                                caller_parties=_s_caller, draft_parties=_s_draft,
                                own_party=bool(_s_caller & _s_draft),
                                independent_hold=False)
                            if not _may:
                                raise RecordsRefusal(403, _reason)
                            return
                        settings_seen = live.get('settings_seen') if isinstance(live.get('settings_seen'), dict) else {}
                        approval_by_another = bool(
                            settings_seen.get('approval_by_another_party')
                            or authority.get('approval_by_another_party')
                            or rules.get('independent_approval'))
                        if not approval_by_another:
                            # A delegation lifted the agent-only own-party refusal (review r1, b1);
                            # a project's independence setting is never lifted by one.
                            return
                        caller_parties = set(http_authority.actor_parties(live, actor, project))
                        if user_id:
                            caller_parties.add(user_id)
                        proposer_parties = (set(http_authority.actor_parties(live, proposer, project))
                                            if isinstance(proposer, str) and proposer else set())
                        if (not isinstance(proposer, str) or not proposer or actor == proposer
                                or bool(caller_parties & proposer_parties)):
                            if by_agent:
                                raise RecordsRefusal(
                                    403,
                                    'An agent holding a coordinator grant may not accept or verify a record '
                                    'whose draft was proposed by its own party while this project requires '
                                    'approval by another party; a delegation does not lift that.')
                            raise RecordsRefusal(
                                403,
                                'A coordinator may not accept or verify a record whose draft was proposed '
                                'by the same party while approval_by_another_party is enabled.')
                    party_check = _party_check
            if action == 'ref' and args[0] == 'verify':
                # endpoint.py's `ref verify` (kittrial-5bb.418): always an unverified report here.
                result = reference_records.write_verification(
                    reference_records.verification_payload(args, attachments), actor, run, operators=operators,
                    verifiers=verifiers, route='web' if by_service else 'endpoint')
            elif action == 'ref':
                payload, document = reference_records.write_payload_and_document(args, attachments, commands=writes)
                result = reference_records.apply_native(
                    payload, actor, run, canonical.path, operator=coordinator,
                    operators=operators, web_coordinator=coordinator, party_check=party_check,
                    web_service=by_service, document=document)
            else:
                result = records.write(
                    args, attachments, actor, run, canonical.path, operators,
                    verifiers=verifiers, web_coordinator=coordinator,
                    party_check=party_check, person=user_id, web_service=by_service)
        except RecordsRefusal as error:
            return envelope(2, stderr=str(error) + '\n', records_status=error.status)
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    if action == 'proposal':
        # endpoint.py's proposal action (kittrial-5bb.68/.70), with the real
        # proposal_records over the emulated native: reads are unfiltered when the HTTP
        # service launched this process; submit and revise bind the verified account;
        # review and decide run only under live HTTP authority.
        try:
            import proposal_records
        except ImportError:  # a revision that predates the action
            raise ValueError('Unknown action')
        operators = configured_operators(canonical.root)
        launched = canonical.authority_config is not None
        by_service = launched and canonical.require_authority
        writes = proposal_records.WRITE_COMMANDS + (proposal_records.HTTP_WRITE_COMMANDS if by_service else ())
        if not args or args[0] not in writes:
            result = proposal_records.read(args, run, actor, operators, project=canonical.path, full=launched)
            return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
        http = proposal_records.http_context(request, canonical.authority_config, canonical.require_authority)
        if launched and http is None:
            raise ValueError('A proposal write through the HTTP service needs live authority')
        result = proposal_records.write(args, attachments, actor, run, canonical.path, operators, http=http)
        return envelope(0, json.dumps(result, ensure_ascii=False) + '\n')
    raise ValueError('Unknown action')


def emulated_initialize(root, name, stage):
    """What ``admin.initialize_project`` leaves, without bd. ``STRICT_ENDPOINT_CREATE_STOP``
    names a stage to stop at (``init`` stops before anything is made)."""
    import project_creation
    stop = os.environ.get('STRICT_ENDPOINT_CREATE_STOP')
    path = Path(root) / 'projects' / name
    path.mkdir(parents=True, exist_ok=True)
    for label in project_creation.STAGES:
        stage(label)
        if label == stop:
            raise RuntimeError('emulated stop at %s' % label)
        if label == 'init':
            (path / '.beads').mkdir(exist_ok=True)
            (path / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            # A test may run code here, in the middle of the work (what holds which lock; a
            # grant revoked meanwhile): ``STRICT_ENDPOINT_CREATE_HOOK`` names a Python file.
            hook = os.environ.get('STRICT_ENDPOINT_CREATE_HOOK')
            if hook:
                exec(compile(Path(hook).read_text(encoding='utf-8'), hook, 'exec'), {'root': root, 'name': name})
    print('Created project %s' % name)


def service_action(root, request, arguments):
    import admin
    import project_creation
    config = None
    if arguments.authority_store and http_authority is not None:
        config = http_authority.AuthorityConfig(arguments.authority_store, arguments.authority_lock)
    try:
        (root / 'projects').mkdir(parents=True, exist_ok=True)
        if request.get('action') == 'create-project':
            admin.project_dir(root, request.get('project'))
            return project_creation.create_action(root, request, config, initialize=emulated_initialize)
        if request.get('action') == 'creation-standing':
            return project_creation.standing_action(root, request, config)
        return project_creation.list_action(root, request, config)
    except Exception as error:  # noqa: BLE001
        answer = envelope(2, stderr='%s: %s\n' % (type(error).__name__, error))
        # As endpoint.main does: a failure to read the server's own configuration file is marked.
        if configuration_fault(root, error):
            answer['fault'] = 'configuration'
        return answer


def main():
    # Mirror endpoint.py: keep stdin/stdout/stderr UTF-8 regardless of host locale or
    # Windows legacy codepage so ensure_ascii=False JSON envelopes never hit cp1252.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--authority-store')
    parser.add_argument('--authority-lock')
    parser.add_argument('--require-authority', action='store_true')
    parser.add_argument('--service-namespace', default='http')
    arguments = parser.parse_args()
    try:
        request = json.loads(sys.stdin.read(2_000_001))
    except Exception as error:  # noqa: BLE001
        print(json.dumps(envelope(2, stderr='bad request: %s\n' % error)))
        return
    root = Path(arguments.root)
    if request.get('action') in ('create-project', 'project-creations', 'creation-standing'):
        # endpoint.py's two service-only actions (kittrial-5bb.118 part 2). The rules are
        # the kit's own (project_creation); only the work of initializing a project is
        # emulated: the directory and the marker add-project leaves, stage by stage.
        print(json.dumps(service_action(root, request, arguments)))
        return
    if os.environ.get('STRICT_ENDPOINT_PROJECTS') == '1':
        # endpoint.py's project rule (kittrial-5bb.80): admin.project_dir refuses a name
        # outside [a-z][a-z0-9]{1,23}, then an uninitialized project is refused, both
        # before any native call. Initialized means <root>/projects/<name>/.beads/metadata.json,
        # exactly as admin.py add-project leaves it.
        import re as _re
        name = request.get('project')
        if not isinstance(name, str) or not _re.fullmatch(r'[a-z][a-z0-9]{1,23}', name):
            print(json.dumps(envelope(2, stderr='ValueError: Project: 2-24 lowercase letters/digits, beginning '
                                                'with a letter\n')))
            return
        if not (root / 'projects' / name / '.beads' / 'metadata.json').is_file():
            print(json.dumps(envelope(2, stderr='ValueError: Unknown/uninitialized project\n')))
            return
        # endpoint.py serves nothing from a creation that has not finished (part 2 revision).
        import project_creation
        unfinished = project_creation.unfinished(root, name)
        if unfinished:
            print(json.dumps(envelope(2, stderr='ValueError: Unknown/uninitialized project: %s\n' % unfinished)))
            return
    canonical = Canonical(root, request.get('project', 'project'), actor=request.get('actor'))
    canonical.authority_config = None
    canonical.require_authority = arguments.require_authority
    journal_path = (http_authority.journal_path(canonical.path)
                    if http_authority is not None and hasattr(http_authority, 'journal_path')
                    else canonical.path / '.http-operations.json')
    tmp = canonical.path / '.attachments'
    tmp.mkdir(parents=True, exist_ok=True)
    config = None
    if http_authority is not None and hasattr(http_authority, 'AuthorityConfig') and \
            arguments.authority_store:
        try:
            config = http_authority.AuthorityConfig(arguments.authority_store,
                                                    arguments.authority_lock,
                                                    arguments.service_namespace)
        except TypeError:                      # an older kit's AuthorityConfig takes two
            config = http_authority.AuthorityConfig(arguments.authority_store,
                                                    arguments.authority_lock)
    canonical.authority_config = config
    # The instrumented runner is the effect's only route to native state: a refusal
    # raised before its first write is proven pre-effect and keeps rc=2.
    run_callable = canonical.run
    runner = None
    if http_authority is not None and hasattr(http_authority, 'NativeRunner'):
        runner = http_authority.NativeRunner(canonical.run)
        run_callable = runner
    try:
        try:
            # endpoint.py's reservation of HTTP id shapes (kittrial-5bb.70), on every action.
            from reserved_comments import refuse_http_actor
        except ImportError:
            refuse_http_actor = None
        if refuse_http_actor is not None:
            refuse_http_actor(request.get('actor'), config is not None)
        denied = http_authority.http_actor_denial(request, config) \
            if http_authority is not None and hasattr(http_authority, 'http_actor_denial') else None
        if denied is not None:
            print(json.dumps(denied))
            return
        # endpoint.py's rule for a name WITHOUT the shape of a web id (kittrial-5bb.184), with the
        # project's tracker rows (kittrial-5bb.188 items 1 and 3). This stub has no session
        # registry, no deployment file and no bd: the names its host "has" are read from
        # <root>/reserved-actors.json when a test put one there. `author-rows` is a planted list
        # of {"name": ..., "when": ...} and stands in for one bd export (and lets the renewal
        # lifetimes be exercised); `authors` is the plain list a test that does not care about the
        # boundary can plant instead. `"tracker": "unreadable"` stands in for an export that
        # answers no rows.
        def reserved(rows=False, own=()):
            planted = root / 'reserved-actors.json'
            names = json.loads(planted.read_text(encoding='utf-8')) if planted.is_file() else {}
            found = {key: names.get(key, []) for key in ('sessions', 'operators', 'verifiers')}
            if rows:
                import actor_names
                if names.get('tracker') in ('unreadable',):
                    # The shape endpoint.tracker_actors answers with its own fault and sentence
                    # since kittrial-5bb.243: a row that cannot be read beside real rows. The
                    # stand-in raises the same exception class, so probes through it see the same
                    # answer shape as the real endpoint (kittrial-5bb.243 r2 review item 3).
                    raise actor_names.TrackerRowsUnreadable(i.get('id') for i in (names.get('unreadable-rows') or
                                                                                  names.get('unreadable_rows') or []))
                if names.get('tracker') in ('cut', 'exit1', 'words'):
                    # The shapes endpoint.tracker_actors turns into the bare host fault: a cut
                    # line, a bd that exited nonzero, or words that are not rows
                    # (kittrial-5bb.188 item 1; revision-3 item 3(1)).
                    raise actor_names.TrackerUnreadable()
                if names.get('tracker') in ('no-slot', 'empty'):
                    # Rows came back without the merge-slot row (`no-slot`), or the readable
                    # tracker holds no rows at all -- a plain `bd init` (`empty`): both are the
                    # missing-slot shape naming the merge-create repair, not the transient fault
                    # (kittrial-5bb.202 item 1 and rev-2).
                    raise actor_names.TrackerMergeSlotMissing()
                marks = [(str(item.get('name') or ''), actor_names.instant(item.get('when')))
                         for item in (names.get('author-rows') or names.get('author_rows') or [])
                         if isinstance(item, dict)]
                windows = [window for window in (own or ())
                           if isinstance(window, (list, tuple)) and len(window) == 2]
                if marks:
                    found['authors'] = sorted(actor_names.tracker_names(marks, None if rows is True else rows,
                                                                        windows))
                else:
                    found['authors'] = names.get('authors', [])
            return found
        denied = http_authority.descriptor_actor_denial(request, config, reserved) \
            if http_authority is not None and hasattr(http_authority, 'descriptor_actor_denial') else None
        if denied is not None:
            print(json.dumps(denied))
            return
        # endpoint.py's comparison of the block with the request it travels with (kittrial-5bb.261).
        denied = http_authority.block_mismatch_denial(request, config) \
            if http_authority is not None and hasattr(http_authority, 'block_mismatch_denial') else None
        if denied is not None:
            print(json.dumps(denied))
            return
        if request.get('action') == 'actor-standing':
            import actor_names
            if request.get('tracker') and config is None:
                # Only the service (launched with an authority store) may make the endpoint
                # read the tracker (kittrial-5bb.188 item 6).
                print(json.dumps(envelope(2, stderr='ValueError: actor-standing with rows is for the '
                                                    'web service only\n')))
                return
            own = request.get('own') if request.get('tracker') else ()
            rows = request.get('tracker')
            rows = rows if isinstance(rows, str) else bool(rows)
            print(json.dumps(envelope(0, stdout=json.dumps({'schema_version': 1, 'names': {
                name: actor_names.collision(name, **reserved(rows, own))
                for name in request.get('args') or []}}))))
            return
        if request.get('action') == 'web-guidance':
            # Emulate transport only; use the actual canonical file/authority adapter.
            # Actual HTTP/native qualification is test_web_guidance_http, not this stub.
            from web_guidance import web_action
            print(json.dumps(web_action(canonical.path, request.get('project'), request, config)))
            return
        if request.get('action') == 'set-onboarding':
            # endpoint.py's service-only action (kittrial-5bb.118 part 2): the kit's own
            # rules, which run their own guarded section.
            from onboarding import web_action
            print(json.dumps(web_action(canonical.path, request.get('project'), request, config)))
            return
        if http_authority is not None and hasattr(http_authority, 'run_guarded'):
            parameters = inspect.signature(http_authority.run_guarded).parameters
            kwargs = {}
            if 'authority_config' in parameters:
                kwargs = {'authority_config': config,
                          'require_authority': arguments.require_authority}
            if 'runner' in parameters:
                kwargs['runner'] = runner

            def effect():
                try:
                    return dispatch(canonical, request, tmp, run_callable)
                except OSError as error:
                    # endpoint.py reads its configuration before it reserves the operation, so a file it cannot open
                    # refuses. Here the file is read inside: the same answer, while nothing was written, releases the
                    # reservation. Any other OSError, or one after a write, leaves the outcome unknown.
                    if runner is None or runner.attempted_write or not configuration_fault(root, error):
                        raise
                    return envelope(2, stderr='%s: %s\n' % (type(error).__name__, error), fault='configuration')
            answer = http_authority.run_guarded(request, journal_path, effect, **kwargs)
        else:
            answer = dispatch(canonical, request, tmp, run_callable)
    except Exception as error:  # noqa: BLE001 - report, never traceback
        answer = envelope(2, stderr='%s: %s\n' % (type(error).__name__, error))
        if isinstance(error, OSError):
            answer['fault'] = 'os-error'
        try:
            from review_workflow import SameCommitChangesRequested
        except ImportError:
            SameCommitChangesRequested = ()
        if isinstance(error, SameCommitChangesRequested):
            answer['stderr'] = 'ValueError: %s\n' % error
            answer['review_status'] = 409
            answer['review_id'] = error.review_id
            answer['review_answered'] = bool(getattr(error, 'answered', False))
        try:
            from run_evidence import RunEvidenceRefusal
        except ImportError:                    # a revision that predates run evidence (kittrial-2lqz)
            RunEvidenceRefusal = ()
        if isinstance(error, RunEvidenceRefusal):
            answer['stderr'] = 'ValueError: %s\n' % error
            answer['refused'] = 'run-evidence'
        import actor_names                    # a local import elsewhere in main() shadows the module name
        if isinstance(error, actor_names.TrackerUnreadable):
            # As endpoint.main does: an export that could not be read is a host fault the
            # service reads as 503 "nothing was changed" (kittrial-5bb.188 item 1).
            answer['fault'] = 'tracker'
        if isinstance(error, actor_names.TrackerRowsUnreadable):
            # As endpoint.main does since kittrial-5bb.243: a row that cannot be read is
            # its own fault, with the ids as a bounded field beside the sentence.
            answer['fault'] = 'unreadable-rows'
            answer['unreadable_rows'] = list(error.ids or ())
            answer['unreadable_total'] = error.total
        if isinstance(error, actor_names.TrackerMergeSlotMissing):
            # A read without a merge slot is not transient: its own mark, so the service says
            # what to do (merge-create) rather than "try again shortly" (kittrial-5bb.202 item 1).
            answer['fault'] = 'merge-slot'
        if configuration_fault(root, error):
            # Not a fault of the request (kittrial-5bb.156): the service says so in its own words, and keeps
            # the path this line names to its log.
            if isinstance(error, ValueError):
                answer['stderr'] = 'ValueError: %s\n' % error
            answer['fault'] = 'configuration'
    print(json.dumps(answer, ensure_ascii=False))


if __name__ == '__main__':
    main()
