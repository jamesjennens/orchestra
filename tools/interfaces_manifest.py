"""The interfaces.json format, version 1 (INTERFACE_DISCIPLINE section 2, PM 2026-11-28): parse and validate.

Each release carries an ``interfaces.json`` naming the register interfaces it provides, consumes and implements:

    {"schema_version": 1, "component": "<name>", "release": "<commit sha>",
     "provides":   [{"key": "iface.<name>.v<major>", "revision": <int>, "schema_sha256": "<sha>"}],
     "consumes":   [{"key": "iface.<name>.v<major>", "min_revision": <int>}],
     "implements": [{"key": "iface.<name>.v<major>", "revision": <int>}]}          (implements: optional)

Any entry may carry an optional ``note`` string. Keys are register keys: the major is part of the key. A draft is a
key with the ``-draft.`` segment (``iface.<name>-draft.v1``; PM ruling 2026-12-04); office-only keys are
``iface.office.*`` (the office operating model, section 2).

Library only (kittrial-5bb.618). The installer (tools/office_release.py) runs under the host's Python 3.6, so this is
Python 3.6 standard library only. A refusal is a ``ManifestError`` whose text names where, on one short line.

The install check (slice 3; the PM's answers Q2-Q4, 2026-12-06) compares a release with the box's
installed-interfaces/ folder: one <component>.json per installed component, its current interfaces.json. It is a
reusable check for any component's release and never runs vectors (Q3): those are each component's own job.
"""
import json
import os
import re
import time

#: The register's key grammar, copied from interface_records.KEY (a test pins the two equal): the installer cannot
#: import the register module.
KEY = re.compile(r'iface\.([a-z][a-z0-9]*(?:[.-][a-z0-9]+)*)\.v([1-9][0-9]{0,5})\Z')
COMPONENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z', re.ASCII)
RELEASE = re.compile(r'[0-9a-f]{40}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
NOTE_MAX = 500
BYTES_MAX = 1048576
DRAFT_SEGMENT = '-draft.'
OFFICE_PREFIX = 'iface.office.'

TOP_REQUIRED = ('schema_version', 'component', 'release', 'provides', 'consumes')
TOP_OPTIONAL = ('implements',)
ROLES = {
    'provides': ('key', 'revision', 'schema_sha256'),
    'consumes': ('key', 'min_revision'),
    'implements': ('key', 'revision'),
}


class ManifestError(ValueError):
    """interfaces.json is not format version 1. The text names where, in one short line."""


def _refuse(where, what):
    raise ManifestError(('%s: %s' % (where, what)) if where else what)


def _no_duplicate_names(pairs):
    seen = {}
    for name, value in pairs:
        if name in seen:
            _refuse('', 'a name appears twice in one object: %s' % name[:40])
        seen[name] = value
    return seen


def _no_constant(text):
    _refuse('', 'not JSON: %s' % text)


def is_draft(key):
    """A draft interface: its key carries the '-draft.' segment (PM ruling relayed 2026-12-04 18:43Z)."""
    return DRAFT_SEGMENT in key


def is_office(key):
    """An office-only interface (the office operating model, section 2): iface.office.<name>.v<major>."""
    return key.startswith(OFFICE_PREFIX)


def name_and_major(key):
    """('<name>', major) of a register key."""
    found = KEY.match(key) if isinstance(key, str) else None
    if found is None:
        _refuse('', 'not a register key')
    return found.group(1), int(found.group(2))


def _revision(value, where):
    if type(value) is not int or value < 1:
        _refuse(where, 'must be a whole number from 1')
    return value


def _entry(role, index, entry):
    where = '%s[%d]' % (role, index)
    if not isinstance(entry, dict):
        _refuse(where, 'must be an object')
    required = ROLES[role]
    allowed = set(required) | {'note'}
    unknown = sorted(set(entry) - allowed)
    if unknown:
        _refuse(where, 'unknown field %s' % unknown[0][:30])
    for field in required:
        if field not in entry:
            _refuse(where, 'missing %s' % field)
    key = entry['key']
    if not isinstance(key, str) or KEY.match(key) is None:
        _refuse(where + '.key', 'not a register key iface.<name>.v<major>')
    for field in ('revision', 'min_revision'):
        if field in required:
            _revision(entry[field], '%s.%s' % (where, field))
    if 'schema_sha256' in required:
        if not isinstance(entry['schema_sha256'], str) or SHA256.match(entry['schema_sha256']) is None:
            _refuse(where + '.schema_sha256', 'must be 64 lowercase hex')
    if 'note' in entry:
        note = entry['note']
        if not isinstance(note, str) or not note or len(note) > NOTE_MAX \
                or any(ord(c) < 32 or ord(c) == 127 for c in note):
            _refuse(where + '.note', 'must be one line of 1 to %d characters' % NOTE_MAX)
    return key


def parse(raw):
    """The validated interfaces.json document from its bytes, exactly as written (nothing added or coerced)."""
    if not isinstance(raw, bytes):
        _refuse('', 'interfaces.json must be read as bytes')
    if len(raw) > BYTES_MAX:
        _refuse('', 'interfaces.json is larger than %d bytes' % BYTES_MAX)
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        _refuse('', 'interfaces.json is not UTF-8')
    if text.startswith('﻿'):
        _refuse('', 'interfaces.json starts with a byte order mark')
    try:
        document = json.loads(text, object_pairs_hook=_no_duplicate_names, parse_constant=_no_constant)
    except ValueError as error:
        if isinstance(error, ManifestError):
            raise
        _refuse('', 'interfaces.json is not JSON')
    if not isinstance(document, dict):
        _refuse('', 'interfaces.json must be a JSON object')
    unknown = sorted(set(document) - set(TOP_REQUIRED) - set(TOP_OPTIONAL))
    if unknown:
        _refuse('', 'unknown top-level field %s' % unknown[0][:30])
    for field in TOP_REQUIRED:
        if field not in document:
            _refuse('', 'missing top-level field %s' % field)
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        _refuse('schema_version', 'must be 1')
    if not isinstance(document['component'], str) or COMPONENT.match(document['component']) is None:
        _refuse('component', 'must be a name of up to 80 safe characters')
    if not isinstance(document['release'], str) or RELEASE.match(document['release']) is None:
        _refuse('release', 'must be a full 40-hex commit sha')
    for role in ROLES:
        if role not in document:
            continue
        entries = document[role]
        if not isinstance(entries, list):
            _refuse(role, 'must be a list')
        seen = set()
        for index, entry in enumerate(entries):
            key = _entry(role, index, entry)
            if key in seen:
                _refuse('%s[%d].key' % (role, index), 'listed twice in %s' % role)
            seen.add(key)
    return document



# -- The install check and the installed records (kittrial-5bb.618 slice 3) -------------------------------------------

LOG_NAME = 'install-log.jsonl'
REFUSE, WARN = 'refuse', 'warn'


def _providers(documents):
    """{key: highest provided revision} and {interface name: {major, ...}} over the given interfaces.json documents."""
    keys, names = {}, {}
    for document in documents:
        for entry in document.get('provides') or ():
            keys[entry['key']] = max(keys.get(entry['key'], 0), entry['revision'])
            name, major = name_and_major(entry['key'])
            names.setdefault(name, set()).add(major)
    return keys, names


def _status(entry, keys, names):
    """How one consumes entry stands against the providers: ('ok'|'lower'|'draft'|'major'|'missing', detail)."""
    key, wanted = entry['key'], entry['min_revision']
    if key in keys:
        have = keys[key]
        if is_draft(key):
            return ('draft', (have, wanted)) if have != wanted else ('ok', None)
        return ('lower', (have, wanted)) if have < wanted else ('ok', None)
    name, _ = name_and_major(key)
    if name in names:
        return 'major', sorted(names[name])
    return 'missing', None


def _majors(majors):
    return '/'.join('v%d' % major for major in majors)


def check(release, installed, first_release=False):
    """[(REFUSE|WARN, line), ...], refusals first, for installing ``release`` on a box whose installed-interfaces/ holds
    ``installed`` ({component: interfaces.json document}).

    The release's own old file is replaced by it, so it is never its own provider. ``first_release`` (Q4) downgrades a
    missing provider that no installed file names at all; it is refused when the release's component already has a
    file (release two or later)."""
    own = release['component']
    if first_release and own in installed:
        # r2 (Neon SHOULD 2): a refusal finding, printed and exited (2) like the others, not an error (1).
        return [(REFUSE, 'REFUSED --first-release: %s already has a record (release two)' % own)]
    others = [document for component, document in sorted(installed.items()) if component != own]
    after_keys, after_names = _providers(others + [release])
    before_keys, before_names = _providers(list(installed.values()))
    findings = []
    for entry in release['consumes']:
        state, detail = _status(entry, after_keys, after_names)
        key = entry['key']
        if state == 'missing':
            findings.append((WARN, 'WARNING %s: no provider (first release)' % key) if first_release
                            else (REFUSE, 'REFUSED %s: no installed provider' % key))
        elif state == 'major':
            findings.append((REFUSE, 'REFUSED %s: box has %s' % (key, _majors(detail))))
        elif state == 'lower':
            findings.append((WARN, 'WARNING %s: box has rev %d, wants %d' % (key, detail[0], detail[1])))
        elif state == 'draft':
            findings.append((WARN, 'WARNING %s: draft, box rev %d, wants %d' % (key, detail[0], detail[1])))
    for component, document in sorted(installed.items()):
        if component == own:
            continue
        for entry in document.get('consumes') or ():
            before, _ = _status(entry, before_keys, before_names)
            if before in ('missing', 'major'):
                continue                                    # unmet already: not this release's refusal
            state, detail = _status(entry, after_keys, after_names)
            key = entry['key']
            if state == 'missing':
                findings.append((REFUSE, 'REFUSED %s: %s needs it; this drops it' % (key, component)))
            elif state == 'major':
                findings.append((REFUSE, 'REFUSED %s: %s needs it; this has %s' % (key, component, _majors(detail))))
            elif state in ('lower', 'draft') and before == 'ok':
                findings.append((WARN, 'WARNING %s: %s wants rev %d, this has %d' % (key, component, detail[1],
                                                                                   detail[0])))
    for role in ROLES:
        for entry in release.get(role) or ():
            if 'note' in entry:
                findings.append((WARN, 'WARNING %s: carries a note' % entry['key']))
    return [finding for finding in findings if finding[0] == REFUSE] + \
        [finding for finding in findings if finding[0] == WARN]


def load_installed(directory):
    """{component: document} from installed-interfaces/; an absent folder is an empty box. A file that is not
    <component>.json of a valid v1 document is refused by its name."""
    found = {}
    if not os.path.isdir(directory):
        return found
    for name in sorted(os.listdir(directory)):
        if not name.endswith('.json') or name.startswith('.'):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, 'rb') as handle:
                document = parse(handle.read())
        except (OSError, ManifestError) as error:
            raise ManifestError('installed-interfaces/%s: %s' % (name[:40], (getattr(error, 'strerror', None) or str(error))[:40]))
        if document['component'] + '.json' != name:
            raise ManifestError('installed-interfaces/%s names %s' % (name[:40], document['component'][:30]))
        found[document['component']] = document
    return found


def preflight(directory):
    """The record folder exists and can be written, BEFORE anything is switched (C3)."""
    try:
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, '.write-probe-%d' % os.getpid())
        with open(probe, 'wb'):
            pass
        os.remove(probe)
    except OSError:
        raise ManifestError('cannot write %s' % directory)


def write_record(directory, raw):
    """installed-interfaces/<component>.json := ``raw``, atomically (a temporary file, then a rename), read-only."""
    component = parse(raw)['component']
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, component + '.json')
    temporary = os.path.join(directory, '.%s.json.%d' % (component, os.getpid()))
    with open(temporary, 'wb') as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, 0o444)
    _writable(target)                       # r2: Windows refuses to replace a read-only file (WinError 5)
    try:
        os.replace(temporary, target)
    except OSError:
        # r3 (GLM N-1): a failed replace leaves the old record read-only again and no temporary behind.
        _read_only(target)
        if os.path.lexists(temporary):
            os.chmod(temporary, 0o644)
            os.remove(temporary)
        raise
    return component


def _read_only(path):
    if os.path.lexists(path) and not os.path.islink(path):
        os.chmod(path, 0o444)


def _writable(path):
    """Make an existing record writable just before it is replaced or removed; the result stays read-only."""
    if os.path.lexists(path) and not os.path.islink(path):
        os.chmod(path, 0o644)


def remove_record(directory, component):
    """No record for ``component``: the release now current carries no interfaces.json."""
    path = os.path.join(directory, component + '.json')
    if os.path.lexists(path):
        _writable(path)                     # r2: as above, for a removal
        try:
            os.remove(path)
        except OSError:
            _read_only(path)                # r3 (GLM N-1): a failed removal leaves it read-only again
            raise


def log_event(directory, event):
    """Append one line to installed-interfaces/install-log.jsonl (the install checkpoint's local record)."""
    os.makedirs(directory, exist_ok=True)
    line = dict(event, at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    with open(os.path.join(directory, LOG_NAME), 'a') as handle:
        handle.write(json.dumps(line, sort_keys=True) + '\n')


# -- Phone-readable text (kittrial-5bb.618 slice 4; coordinator C5) ---------------------------------------------------

WIDTH = 72
ELLIPSIS = '...'
_FINDING = re.compile(r'(REFUSED|WARNING) (iface\.\S+?): (.*)\Z', re.DOTALL)


def _pieces(key):
    """The key cut AFTER each '.' or '-', so the pieces join back to the key and no token is split."""
    return re.findall(r'[^.-]+[.-]?|[.-]', key)


def _wrap(pieces, width, indent):
    """Lines of at most ``width`` made of whole pieces, each line after the first indented; a piece longer than the
    line stands alone, whole."""
    lines, line = [], ''
    for piece in pieces:
        if line and len(line) + len(piece) > width:
            lines.append(line)
            line = indent
        line += piece
    if line.strip():
        lines.append(line)
    return lines


def _elide(key, budget):
    """The key with middle tokens replaced by '...', at boundaries, within ``budget`` if it can be; else as short as
    it gets (its first and last tokens)."""
    tokens = re.split(r'([.-])', key)          # tokens at even places, separators between
    words = tokens[0::2]
    if len(key) <= budget or len(words) <= 2:
        return key
    keep_head, keep_tail = len(words) - 1, 1
    while keep_head >= 1:
        head = ''.join(tokens[:2 * keep_head])               # whole tokens and their separators
        tail = ''.join(tokens[-(2 * keep_tail - 1):])
        candidate = head.rstrip('.-') + ELLIPSIS + tail
        if len(candidate) <= budget or keep_head == 1:
            return candidate
        keep_head -= 1


def phone(line):
    """The printed lines of one finding: as it is when it fits in WIDTH, else with its key elided at a boundary and
    the full key below, and long text wrapped at spaces. Never cuts a token."""
    if len(line) <= WIDTH:
        return [line]
    found = _FINDING.match(line)
    if found is None:
        return [entry.rstrip() for entry in _wrap([word + ' ' for word in line.split(' ')], WIDTH, '  ')]
    prefix, key, text = found.groups()
    budget = WIDTH - len(prefix) - len(': ') - len(text) - 1
    short = _elide(key, max(budget, 0))
    first = '%s %s: %s' % (prefix, short, text)
    if len(first) <= WIDTH:
        lines = [first]
    else:
        if len('%s %s:' % (prefix, key)) <= WIDTH:
            short = key                    # the text is what is long: the key stays whole, the text wraps
        lines = _wrap([word + ' ' for word in ('%s %s:' % (prefix, short)).split(' ')] +
                      [word + ' ' for word in text.split(' ')], WIDTH, '  ')
        lines = [entry.rstrip() for entry in lines]
    if short != key:
        lines.extend(entry.rstrip() for entry in _wrap(['  key: '] + _pieces(key), WIDTH, '  '))
    return lines
