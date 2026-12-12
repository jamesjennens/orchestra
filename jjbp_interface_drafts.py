"""Private configuration and provenance for the JJBP staging draft route."""
from datetime import datetime, timezone
import hmac
import os
from pathlib import Path
import re
import secrets
import stat
import sys

from coordination import atomic
import record_json
from requirements import canonical_bytes, content_hash
from sessions import valid_actor, valid_principal


AREA = 'jjbp'
ROUTE = 'ssh-jjbp-staging'
SETTING = 'jjbp_interface_drafts'
JOURNAL = '.interface-ssh-provenance'
HEX = re.compile(r'[0-9a-f]{64}')
OPTIONS = frozenset(('enabled', 'wrapper', 'program', 'principal', 'coordinator'))
FIELDS = frozenset(('schema_version', 'route', 'program', 'id', 'key', 'revision',
                    'record_sha256', 'actor', 'principal', 'operation_id',
                    'status', 'comment_id', 'mac'))


def _private(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or (os.name != 'nt' and
            (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
        raise ValueError('Staging configuration and provenance must be private and host-owned')


def _options(value):
    from admin import validate_name
    from reserved_comments import http_actor_like

    if not isinstance(value, dict) or set(value) != OPTIONS or type(value['enabled']) is not bool:
        raise ValueError('Expected one JJBP staging configuration and one coordinator')
    wrapper = value['wrapper']
    if not isinstance(wrapper, str) or not Path(wrapper).is_absolute() or Path(wrapper).name != 'staging_endpoint.py':
        raise ValueError('Expected the absolute JJBP staging wrapper path')
    if not isinstance(value['program'], str) or validate_name(value['program']) == AREA:
        raise ValueError('Expected one program project distinct from jjbp')
    valid_principal(value['principal'], 'JJBP staging principal')
    actor = valid_actor(value['coordinator'], 'JJBP staging coordinator')
    if http_actor_like(actor):
        raise ValueError('JJBP staging must name a bound host actor')
    return value


def _document(root):
    from admin import _unique_json_object, read_regular_text

    path = Path(root) / 'deployment.private.json'
    _private(path)
    data = record_json.loads(read_regular_text(path), object_pairs_hook=_unique_json_object)
    if not isinstance(data, dict):
        raise ValueError('Unreadable JJBP staging deployment configuration')
    return data


def setting(document):
    if SETTING not in document:
        return None
    value = document[SETTING]
    if not isinstance(value, dict) or set(value) != OPTIONS | {'proof_secret'}:
        raise ValueError('Expected one complete JJBP staging configuration')
    _options({key: value[key] for key in OPTIONS})
    if not _digest(value['proof_secret']):
        raise ValueError('Invalid JJBP staging provenance configuration')
    return value


def configure(root, actor, options):
    """Host-only operation. Commit the policy and its audit in one private replacement."""
    import admin
    import interface_lock
    from keyed_records import require_configured_operator
    from sessions import owners

    with interface_lock.held(root), admin.deployment_config_lock(root):
        operators = admin.operators(root, strict=True)
        require_configured_operator(actor, operators, 'configure JJBP staging interface drafts')
        options = dict(_options(options))
        options['wrapper'] = str(Path(options['wrapper']).resolve(strict=options['enabled']))
        if options['enabled'] and not Path(options['wrapper']).is_file():
            raise ValueError('Expected a regular JJBP staging wrapper file')
        _options(options)
        document = _document(root)
        prior = setting(document)
        project = admin.project_dir(root, options['program'])
        if options['enabled'] and (options['coordinator'] in operators or
                owners(project).get(options['coordinator']) != options['principal']):
            raise ValueError('The staging coordinator must be the bound non-operator actor in the program')
        before = {key: prior[key] for key in OPTIONS} if prior is not None else None
        if before == options:
            return {'changed': False, **options}
        history = document.get(SETTING + '_audit', [])
        if not isinstance(history, list):
            raise ValueError('JJBP staging configuration audit is unreadable')
        document[SETTING] = dict(options, proof_secret=prior['proof_secret'] if prior else secrets.token_hex(32))
        event = {'actor': actor, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                 'before': before, 'after': options}
        document[SETTING + '_audit'] = [*history[-199:], event]
        admin.atomic_private_write(Path(root) / 'deployment.private.json',
                                   canonical_bytes(document).decode('utf-8'))
        return {'changed': True, **options}


def live_binding(options, path, operators):
    from sessions import owners

    return (options['coordinator'] not in operators and
            owners(path).get(options['coordinator']) == options['principal'])


def running_program_file():
    """Return the resolved regular file of the running Python program."""
    main_file = getattr(sys.modules.get('__main__'), '__file__', None)
    try:
        running = Path(main_file).resolve(strict=True)
        return running if running.is_file() else None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def admitted(root, path, wrapper, project, actor, principal, projects):
    """Evaluate the host launch and the live project registry, never request origin."""
    from admin import operators

    try:
        options = setting(_document(root))
        if options is None or not options['enabled']:
            return None
        if (project != options['program'] or actor != options['coordinator']
                or principal != options['principal'] or not isinstance(projects, frozenset)
                or projects != frozenset((AREA, project))
                or running_program_file() != Path(options['wrapper'])
                or str(Path(wrapper).resolve(strict=True)) != options['wrapper']
                or not live_binding(options, path, operators(root))):
            return None
        return options
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def _digest(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def _file_name(program, anchor, revision):
    return content_hash({'program': program, 'id': anchor, 'revision': revision}) + '.json'


def validate_entry(entry, filename, program=None):
    """Validate the closed sidecar format for reads, backup and restore."""
    from admin import validate_name
    from interface_records import valid_key

    if not isinstance(entry, dict) or set(entry) != FIELDS or type(entry['schema_version']) is not int \
            or entry['schema_version'] != 1 or entry['route'] != ROUTE:
        raise ValueError('Invalid JJBP staging provenance')
    if not isinstance(entry['program'], str) or validate_name(entry['program']) == AREA \
            or (program is not None and entry['program'] != program):
        raise ValueError('JJBP staging provenance is for a different program')
    valid_key(entry['key'])
    valid_actor(entry['actor'])
    valid_principal(entry['principal'])
    if any(not isinstance(entry[key], str) or not entry[key] or len(entry[key]) > 160
           for key in ('id', 'operation_id')) or type(entry['revision']) is not int or entry['revision'] < 1:
        raise ValueError('Invalid JJBP staging revision binding')
    if filename != _file_name(entry['program'], entry['id'], entry['revision']) \
            or not _digest(entry['record_sha256']) or not _digest(entry['mac']):
        raise ValueError('Invalid JJBP staging provenance digest or path')
    comment = entry['comment_id']
    if entry['status'] == 'pending' and comment is None:
        return entry
    if entry['status'] == 'complete' and isinstance(comment, str) and 0 < len(comment) <= 160:
        return entry
    raise ValueError('Invalid JJBP staging provenance completion')


def _signature(data, secret):
    fields = {key: value for key, value in data.items() if key != 'mac'}
    return hmac.digest(bytes.fromhex(secret), canonical_bytes(fields), 'sha256').hex()


def _load(path, secret, program):
    from admin import _unique_json_object, read_regular_text

    try:
        _private(path.parent, directory=True)
        _private(path)
    except FileNotFoundError:
        return None
    data = record_json.loads(read_regular_text(path, limit=8192), object_pairs_hook=_unique_json_object)
    validate_entry(data, path.name, program)
    if secret is not None and not hmac.compare_digest(data['mac'], _signature(data, secret)):
        raise ValueError('JJBP staging provenance authentication failed')
    return data


def _store(path, data, secret, program):
    signed = dict(data, mac=_signature(data, secret))
    validate_entry(signed, path.name, program)
    try:
        atomic(path, signed, mode=0o600)
    except OSError:
        raise ValueError('Could not write the private JJBP staging provenance') from None
    return signed


def _comment(row, record, actor):
    from interface_records import KIND

    body = KIND.entry_comment(record)
    hits = [comment for comment in row.get('comments') or []
            if isinstance(comment, dict) and comment.get('text') == body]
    if len(hits) != 1 or hits[0].get('author') != actor or not hits[0].get('id'):
        return None
    return hits[0]['id']


def writer(path, options, operation_id):
    """Return two hooks for one draft write, called with the project lock held."""
    program = options['program']
    secret = options['proof_secret']
    folder = Path(path) / JOURNAL

    def begin(row, record, actor, existing):
        target = folder / _file_name(program, row['id'], record['revision'])
        candidate = {'schema_version': 1, 'route': ROUTE, 'program': program, 'id': row['id'],
                     'key': record['key'], 'revision': record['revision'], 'record_sha256': record['sha256'],
                     'actor': actor, 'principal': options['principal'], 'operation_id': operation_id,
                     'status': 'pending', 'comment_id': None}
        try:
            prior = _load(target, secret, program)
        except OSError:
            raise ValueError('Could not read the private JJBP staging provenance') from None
        if prior is not None:
            if any(prior[key] != value for key, value in candidate.items() if key not in ('status', 'comment_id')):
                raise ValueError('JJBP staging provenance belongs to a different draft attempt')
            return prior
        if existing:
            raise ValueError('An existing draft cannot acquire staging provenance on retry')
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
            _private(folder, directory=True)
        except OSError:
            raise ValueError('Could not create the private JJBP staging provenance directory') from None
        return _store(target, candidate, secret, program)

    def complete(binding, row, record):
        comment = _comment(row, record, binding['actor'])
        if comment is None or (binding['status'] == 'complete' and binding['comment_id'] != comment):
            raise ValueError('Could not confirm the exact JJBP staging draft comment')
        if binding['status'] == 'pending':
            target = folder / _file_name(program, row['id'], record['revision'])
            _store(target, dict(binding, status='complete', comment_id=comment), secret, program)

    return begin, complete


def proof(path, options, row, draft):
    """The exact completed binding or None, including on damage or journal loss."""
    if draft is None or draft['acceptance_state'] != 'draft' or draft['owner_project'] != AREA:
        return None
    if options is None or options['program'] != Path(path).name:
        return None
    target = Path(path) / JOURNAL / _file_name(options['program'], row['id'], draft['revision'])
    try:
        entry = _load(target, options['proof_secret'], options['program'])
        if (entry is not None and entry['status'] == 'complete' and entry['key'] == draft['key']
                and entry['record_sha256'] == draft['sha256']
                and entry['actor'] == options['coordinator'] and entry['principal'] == options['principal']
                and _comment(row, draft, entry['actor']) == entry['comment_id']):
            return entry
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return None


def current_setting(root):
    try:
        return setting(_document(root))
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def check_lineage(context, path, options, payload, actor):
    """Check the same locked snapshot that the draft writer is about to use."""
    from interface_records import KIND, DraftRefusal

    key = payload['key']
    owner = context.stored_owner(key)
    if owner is None and payload['operation'] == 'propose':
        return
    if owner != AREA:
        raise DraftRefusal('JJBP staging may change only a draft owned by jjbp')
    if payload['owner_project'] != owner:
        raise DraftRefusal('JJBP staging cannot change the stored owner_project')
    rows = context.own()
    entry = KIND.find_entry(rows, key, context.operators)
    row = next(row for row in rows if row.get('id') == entry['native_id'])
    raw = KIND.existing_revisions(row)
    if (any(item['acceptance_state'] != 'draft' for item in raw.values()) or
            KIND.existing_acceptances(row)):
        raise DraftRefusal('JJBP staging may change only a never-accepted draft')
    live = KIND.live_row(row, context.operators)[0]
    revisions = KIND.existing_revisions(live)
    if not revisions:
        raise DraftRefusal('No current JJBP staging draft')
    latest = max(revisions)
    if KIND.revision_authors_on(live).get(latest) != actor:
        raise DraftRefusal('The current JJBP staging draft belongs to another actor')
    if payload['operation'] == 'revise':
        # An interrupted retry of the current revision checks the preceding draft.
        # The native CAS and the signed pending binding still require the same operation.
        base = latest - 1 if payload.get('revision') == latest else latest
        if proof(path, options, live, revisions.get(base)) is None:
            raise DraftRefusal('The current draft has no verified JJBP staging provenance')


def _journal_present(folder):
    """Validate the provenance directory itself; False only when genuinely absent."""
    try:
        _private(folder, directory=True)
        return True
    except FileNotFoundError:
        return False


def _last_verified_staging_acceptance(path, row, revisions, operators, target):
    """Highest revision < target accepted through the operator route (admin.py interface-apply)
    with verified staging provenance (r6-1 / ruling kittrial-ci2j)."""
    from interface_records import KIND, _eligible_host_operator
    import keyed_records as core

    journal = Path(path) / KIND.journal
    try:
        info = journal.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(info.st_mode):
        return 0
    live_acceptances = KIND.live_acceptances(row, operators)
    verified = 0
    try:
        entries = list(journal.iterdir())
    except OSError:
        return 0
    for file in entries:
        if file.suffix != '.json' or not core.SHA256_TEXT.fullmatch(file.stem):
            continue
        try:
            if not stat.S_ISREG(file.lstat().st_mode):
                continue
            receipt = core.read_host_json(file)
            core.validate_receipt(receipt)
        except (OSError, ValueError, TypeError):
            continue
        if (receipt.get('operation') != 'accept' or receipt.get('status') != 'complete'
                or receipt.get('staging_provenance_verified') is not True
                or receipt.get('staging_accept_route') != 'operator'
                or not _eligible_host_operator(receipt.get('actor'), operators)
                or receipt.get('id') != row.get('id')):
            continue
        rev = receipt.get('revision')
        if type(rev) is not int or not (1 <= rev < target):
            continue
        rec = revisions.get(rev)
        if rec is None or rec.get('acceptance_state') not in ('accepted', 'superseded'):
            continue
        accepted_sha = (receipt.get('acceptance') or {}).get('record_sha256')
        evidence = live_acceptances.get(rev)
        if (accepted_sha == rec['sha256'] and evidence is not None
                and evidence.get('record_sha256') == rec['sha256']
                and evidence.get('operator') == receipt.get('actor')
                and _eligible_host_operator(evidence.get('operator'), operators)
                and rev > verified):
            verified = rev
    return verified


def _staged_revisions_in_scope(path, row, start_after, target):
    """Bound revisions in (start_after, target]; raises on invalid or unreadable journal."""
    program = Path(path)
    folder = program / JOURNAL
    if not _journal_present(folder):
        return []
    bound = []
    for rev in range(start_after + 1, target + 1):
        binding = folder / _file_name(program.name, row['id'], rev)
        try:
            binding.lstat()
        except FileNotFoundError:
            continue
        bound.append(rev)
    return bound


def _verify_active_staging(path, options, operators, state, payload, acceptor, user_id, row, revisions, target,
                           required_revs=()):
    from http_authority import actor_parties
    from interface_records import DraftRefusal
    from review_workflow import same_party
    from sessions import owners

    if options is None or not options['enabled'] or options['program'] != Path(path).name:
        return None
    draft = revisions.get(target)
    if draft is None or draft['sha256'] != payload.get('record_sha256'):
        return None
    entry = proof(path, options, row, draft)
    if entry is None:
        return None
    for rev in required_revs:
        if rev != target and proof(path, options, row, revisions.get(rev)) is None:
            return None
    try:
        if not live_binding(options, path, operators):
            return None
        ownership = owners(path)
    except (OSError, ValueError):
        return None
    if not all(isinstance(state.get(key), dict) for key in ('agents', 'users', 'credentials')):
        return None
    author = entry['actor']
    callers = set(actor_parties(state, acceptor, options['program']))
    if user_id:
        callers.add(user_id)
    proposers = actor_parties(state, author, options['program'])
    if (same_party(acceptor, author, ownership) or callers & proposers or
            any(ownership.get(party) == entry['principal'] for party in callers)):
        raise DraftRefusal('JJBP staging drafts require an independent accepting party')
    return entry


def web_draft_lineage(root, path, operators, state, payload, acceptor, user_id, row, revisions):
    """Target-level lineage decision over (V, target], independent of author type and setting state."""
    target = payload.get('revision')
    if not isinstance(target, int) or isinstance(target, bool) or target < 1:
        return False
    # opusrev NOTE 4: check for any bindings in 1..target via cheap lstat FIRST so never-staged
    # lineages perform zero .interface-requests journal scans.
    try:
        all_bound = _staged_revisions_in_scope(path, row, 0, target)
    except (OSError, ValueError):
        return False
    if not all_bound:
        return None
    floor = _last_verified_staging_acceptance(path, row, revisions, operators, target)
    bound_revs = [rev for rev in all_bound if rev > floor]
    if not bound_revs:
        return None
    options = current_setting(root)
    entry = _verify_active_staging(
        path, options, operators, state, payload, acceptor, user_id, row, revisions, target, bound_revs,
    )
    return True if entry is not None else False


def web_draft_author(root, path, operators, state, payload, acceptor, user_id, row, revisions, author):
    """Decide the staging author's standing, or leave an unrelated author to the web rule."""
    from http_authority import http_actor_id

    if http_actor_id(author) is not None:
        return None
    options = current_setting(root)
    if options is None or options['program'] != Path(path).name or options['coordinator'] != author:
        return None
    entry = _verify_active_staging(
        path, options, operators, state, payload, acceptor, user_id, row, revisions, payload.get('revision'),
    )
    return entry is not None and entry['actor'] == author


def _valid_authority_state(authority_state, program_name):
    """Validate every nested record read by the PM-standing derivation (r11-c1a / r12-cbb-c1a / v3.2 R5)."""
    from http_authority import ROLES

    if (not isinstance(authority_state, dict)
            or not all(isinstance(authority_state.get(key), dict)
                       for key in ('users', 'memberships', 'agents', 'credentials'))):
        return False
    users = authority_state['users']
    for uid, user in users.items():
        if not isinstance(uid, str) or not uid or not isinstance(user, dict):
            return False
        if user.get('id') != uid:
            return False
        if 'disabled' in user and type(user['disabled']) is not bool:
            return False
        if 'superuser' in user and type(user['superuser']) is not bool:
            return False
    memberships = authority_state['memberships']
    if program_name in memberships:
        prog_members = memberships[program_name]
        if not isinstance(prog_members, dict):
            return False
        for uid, role in prog_members.items():
            if not isinstance(uid, str) or not uid or not isinstance(role, str) or role not in ROLES:
                return False
    agents = authority_state['agents']
    for aid, agent in agents.items():
        if not isinstance(aid, str) or not aid or not isinstance(agent, dict):
            return False
        owner = agent.get('owner')
        if not isinstance(owner, str) or not owner:
            return False
        if 'id' in agent and agent['id'] != aid:
            return False
        if 'enabled' in agent and type(agent['enabled']) is not bool:
            return False
        if 'projects' in agent:
            projects = agent['projects']
            if not isinstance(projects, list) or any(not isinstance(p, str) or not p for p in projects):
                return False
    credentials = authority_state['credentials']
    for cred in credentials.values():
        if not isinstance(cred, dict):
            return False
        user_id = cred.get('user_id')
        if not isinstance(user_id, str) or not user_id:
            return False
        agent_id = cred.get('agent_id')
        if agent_id is not None and (not isinstance(agent_id, str) or not agent_id):
            return False
        project_id = cred.get('project_id')
        if agent_id is None:
            if not isinstance(project_id, str) or not project_id:
                return False
        elif project_id is not None and (not isinstance(project_id, str) or not project_id):
            return False
        actor = cred.get('actor')
        if actor is not None and (not isinstance(actor, str) or not actor):
            return False
    grants = authority_state.get('coordinator_grants')
    if grants is not None:
        if not isinstance(grants, dict):
            return False
        if program_name in grants:
            prog_grants = grants[program_name]
            if not isinstance(prog_grants, dict):
                return False
            for aid, grant in prog_grants.items():
                if (not isinstance(aid, str) or not aid or not isinstance(grant, dict)
                        or not isinstance(grant.get('granted_by'), str) or not grant['granted_by']):
                    return False
    return True


def _validate_raw_operators(root):
    """Validate raw configured `operators` entries from deployment.private.json before
    recovery.configured_operators normalization silently drops invalid items (r11-c1b / R5).
    """
    from admin import deployment_document
    from interface_records import DraftRefusal
    import recovery

    marker = Path(root) / 'deployment.private.json'
    try:
        marker.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise DraftRefusal('Operator allowlist is unreadable; refusing JJBP staging escape-hatch acceptance') from None
    try:
        raw = deployment_document(marker).get('operators')
    except (OSError, ValueError, TypeError, RecursionError):
        raise DraftRefusal('Operator allowlist is unreadable; refusing JJBP staging escape-hatch acceptance') from None
    if raw is None:
        return
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        items = [raw]
    else:
        raise DraftRefusal('Operator allowlist is malformed; refusing JJBP staging escape-hatch acceptance')
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise DraftRefusal('Operator allowlist is malformed; refusing JJBP staging escape-hatch acceptance')
        try:
            recovery.identity(item.strip(), 'Invalid configured operator identity')
        except ValueError:
            raise DraftRefusal('Operator allowlist is malformed; refusing JJBP staging escape-hatch acceptance') from None


def _author_in_operator_pm_party(rev_author, binding_principal, operators, ownership, program_name,
                                  authority_state=None):
    """Pre-S1 operator/PM-party check for a bound staging author (AUTHORITY-670 v2.1 §4 C1 / v3.2 E5).

    S1 swap point (kittrial-5bb.697): replace with S1's shared authority/party derivation once S1 lands.
    the party derivation opens neither file; the pre-existing staging-provenance check reads
    deployment.private.json via current_setting, unchanged. Uses only the supplied ``operators``,
    ``ownership``, and optional ``authority_state`` (populated only when ``--state`` was passed).
    Any unreadable or malformed input fails closed with ``DraftRefusal`` (v3.2 R5).
    """
    from http_authority import actor_parties, still_coordinates
    from interface_records import DraftRefusal
    import recovery
    from review_workflow import listed_operator_actor

    if operators is None or isinstance(operators, (str, bytes)):
        raise DraftRefusal('Operator allowlist is unavailable; refusing JJBP staging escape-hatch acceptance')
    try:
        operator_list = tuple(operators)
        if any(not isinstance(name, str) or not name for name in operator_list):
            raise DraftRefusal('Operator allowlist is malformed; refusing JJBP staging escape-hatch acceptance')
        for name in operator_list:
            recovery.identity(name, 'Invalid configured operator identity')
        if listed_operator_actor(rev_author, operator_list, ownership):
            return True
    except DraftRefusal:
        raise
    except (OSError, ValueError, TypeError):
        raise DraftRefusal('Operator allowlist or session registry is unreadable; '
                           'refusing JJBP staging escape-hatch acceptance') from None

    if binding_principal is not None and any(ownership.get(op) == binding_principal for op in operator_list):
        return True

    if authority_state is None or authority_state == {}:
        return False
    if not _valid_authority_state(authority_state, program_name):
        raise DraftRefusal('Supplied authority state is malformed; refusing JJBP staging escape-hatch acceptance')

    try:
        parties = actor_parties(authority_state, rev_author, program_name)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise DraftRefusal('Supplied authority state is unreadable; '
                           'refusing JJBP staging escape-hatch acceptance') from None

    users = authority_state['users']
    agents = authority_state['agents']
    for party in parties:
        if not isinstance(party, str) or not party:
            continue
        if party in users and still_coordinates(authority_state, {'kind': 'person', 'user_id': party}, program_name):
            return True
        if party in agents:
            agent = agents[party]
            if not isinstance(agent, dict):
                raise DraftRefusal('Supplied authority state is malformed; '
                                   'refusing JJBP staging escape-hatch acceptance')
            if still_coordinates(
                    authority_state,
                    {'kind': 'agent', 'agent_id': party, 'user_id': agent.get('owner')},
                    program_name):
                return True
    return False


def host_escape_hatch(root, path, operators, row, revisions, target_rev, host_operator, *, authority_state=None):
    """Inspect all bound staging revisions in the current draft cycle for an `admin.py interface-apply`
    accept (r6-2 / r6-3 / NOTE 1).

    For Q2 / R11-O2 scope: the party derivation opens neither file; the pre-existing staging-provenance check reads deployment.private.json via current_setting, unchanged.

    - Returns ``None`` when the provenance directory is genuinely absent or no revision in
      ``(floor, target_rev]`` carries a binding.
    - Refuses any invalid/unreadable provenance directory or invalid binding (including a bad MAC
      when the staging setting names this program and author).
    - Refuses any coordinator accepting its OWN staged revision (whether through the hatch or after
      being added to ``operators``; r6-3), including an operator registered in the area project
      (``jjbp``) to ``data['principal']`` (r11-m1 / decision .693).
    - Refuses any recreated registry lacking the bound staging author (r10-m1), any malformed raw
      configured operator entry before normalization (r11-c1b / R5), and any bound staging author
      in the operator/PM party (r11-c1 / AUTHORITY-670 v2.1 §4 C1).
    - Computes ``hatch_eligible_target`` (True ONLY for a BOUND target or a ruled Case C
      operator-authored superseding draft, NEVER an unbound successor by a web author with standing; r6-2).
    - Computes ``verified`` (True ONLY when the route is enabled for this program, ``target_rev`` is
      bound, every bound revision verifies against live binding + MAC, AND ``host_operator`` is an
      independent party from every bound revision's actor/principal; NOTE 1).
    """
    import interface_records
    from interface_records import DraftRefusal, KIND, _eligible_host_operator
    from review_workflow import same_party
    from sessions import require_owners

    program = Path(path)
    folder = program / JOURNAL
    try:
        present = _journal_present(folder)
    except (OSError, ValueError):
        raise DraftRefusal('JJBP staging provenance directory is invalid or unreadable') from None
    if not present:
        return None
    accepted_before = [rev for rev, rec in revisions.items()
                       if rec.get('acceptance_state') in ('accepted', 'superseded') and rev < target_rev]
    floor = max(accepted_before) if accepted_before else 0
    bound_revs = []
    for rev in range(floor + 1, target_rev + 1):
        binding_path = folder / _file_name(program.name, row['id'], rev)
        try:
            binding_path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise DraftRefusal('JJBP staging provenance binding is unreadable') from None
        bound_revs.append(rev)
    if not bound_revs:
        return None
    rev_authors = KIND.revision_authors_on(row)
    options = current_setting(root)
    try:
        ownership = require_owners(path)
    except (OSError, ValueError):
        raise DraftRefusal('Session registry is missing or unreadable; refusing JJBP staging escape-hatch acceptance') from None
    # r11-m1-area-registry (FIX-X1 narrow): the staging key is bound to {jjbp, program}, so also
    # read jjbp's session registry strictly (absent = no registrations; unreadable = refuse, R5).
    area_dir = program.parent / AREA
    try:
        if area_dir.is_symlink():
            raise ValueError('Area session registry directory must not be a symlink')
        area_file = area_dir / '.sessions.json'
        try:
            area_file.lstat()
        except FileNotFoundError:
            area_ownership = {}
        else:
            area_ownership = require_owners(area_dir)
    except (OSError, ValueError):
        raise DraftRefusal('Session registry is missing or unreadable; refusing JJBP staging escape-hatch acceptance') from None
    _validate_raw_operators(root)
    ctx = interface_records._CONTEXT.get()
    supplied_state = authority_state if authority_state is not None else getattr(ctx, 'authority_state', None)
    bound_by_author = {}
    bound_records = []
    for rev in bound_revs:
        draft = revisions.get(rev)
        rev_author = rev_authors.get(rev)
        if draft is None or draft.get('acceptance_state') != 'draft' or not rev_author:
            raise DraftRefusal('Bound JJBP staging provenance in this cycle is invalid')
        secret = (options['proof_secret']
                  if (options is not None and options['program'] == program.name
                      and options['coordinator'] == rev_author)
                  else None)
        binding_path = folder / _file_name(program.name, row['id'], rev)
        try:
            data = _load(binding_path, secret, program.name)
        except (OSError, ValueError, TypeError, RecursionError):
            raise DraftRefusal('Bound JJBP staging provenance in this cycle is invalid') from None
        if (data is None or data['status'] != 'complete' or data['id'] != row['id']
                or data['key'] != draft['key'] or data['revision'] != rev
                or data['record_sha256'] != draft['sha256'] or data['actor'] != rev_author
                or _comment(row, draft, rev_author) != data['comment_id']):
            raise DraftRefusal('Bound JJBP staging provenance in this cycle is invalid')
        # r6-3 + kittrial-5bb.693 (r8-q1): NO coordinator (nor any operator registered to the
        # same party / principal) may accept its own staged revision, in any setting state.
        if (same_party(host_operator, rev_author, ownership)
                or same_party(host_operator, data['actor'], ownership)
                or ownership.get(host_operator) == data['principal']):
            raise DraftRefusal('A staging coordinator or same-party operator cannot accept its own staged interface revision')
        if area_ownership.get(host_operator) in {data['principal'], ownership.get(rev_author)} - {None}:
            raise DraftRefusal('A staging coordinator or same-party operator cannot accept its own staged interface revision')
        # r10-m1-recreated-registry (AUTHORITY-670 v2.1 §1): placed AFTER the party refusal so
        # detectable same-party operators keep the party message while a recreated registry lacking
        # the bound staging author fails closed for every accepting operator.
        if rev_author not in ownership:
            raise DraftRefusal('The session registry no longer records the bound staging author; '
                               'refusing JJBP staging escape-hatch acceptance')
        # r11-c1-operator-party-author (AUTHORITY-670 v2.1 §4 C1 / v3.2 E5): refuse any bound
        # staging author in the operator/PM party, in addition to the per-principal and §1 checks.
        if _author_in_operator_pm_party(
                rev_author, data['principal'], operators, ownership, program.name, supplied_state):
            raise DraftRefusal('A staging author in the operator or PM party cannot be accepted '
                               'through the JJBP staging escape hatch')
        if any(area_ownership.get(op) in {data['principal'], ownership.get(rev_author)} - {None}
               for op in operators):
            raise DraftRefusal('A staging author in the operator or PM party cannot be accepted '
                               'through the JJBP staging escape hatch')
        bound_by_author.setdefault(rev_author, []).append(rev)
        bound_records.append((rev, rev_author, data))
    target_is_bound = target_rev in bound_revs
    target_author = rev_authors.get(target_rev)
    target_rec = revisions.get(target_rev) or {}
    # r6-2: hatch applies ONLY to a bound target or a ruled Case C operator-authored supersession.
    target_is_case_c = (
        not target_is_bound
        and _eligible_host_operator(target_author, operators)
        and 'attribution' in target_rec
    )
    hatch_eligible_target = target_is_bound or target_is_case_c
    verified = False
    if (target_is_bound and options is not None and options['enabled']
            and options['program'] == program.name):
        try:
            if (live_binding(options, path, operators)
                    and proof(path, options, row, revisions.get(target_rev)) is not None
                    and all(proof(path, options, row, revisions.get(rev)) is not None for rev in bound_revs)):
                verified = True
        except (OSError, ValueError):
            verified = False
    return {
        'bound_revisions': sorted(bound_revs),
        'bound_by_author': bound_by_author,
        'hatch_eligible_target': hatch_eligible_target,
        'verified': verified,
    }


def origin_for_view(path, options, row, view, operators):
    from interface_records import KIND

    if options is None or row is None:
        return None
    draft = view.get('proposed')
    if draft is None and view.get('record') is not None:
        try:
            live = KIND.live_row(row, operators)[0]
            draft = KIND.existing_revisions(live).get(view['record']['revision'] - 1)
        except (ValueError, TypeError, KeyError):
            return None
    entry = proof(path, options, row, draft)
    return {key: entry[key] for key in ('route', 'principal', 'actor')} if entry else None
