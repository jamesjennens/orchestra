"""interfaces.json generated from the program interface register at release build (kittrial-5bb.618 slice 2).

INTERFACE_DISCIPLINE section 2 (PM 11-28): "the release builder generates the file from the register, so it can't
drift". The component commits `interfaces.declared.json`, naming only the KEYS it provides (with the path of the
shipped schema under contracts/), consumes (with min_revision) and implements (with revision), and an optional note
on any entry. The register is read from a SAVED snapshot (coordinator C4): {"schema_version": 1, "items": [the output
of `interface get KEY --json`, ...]}, so the build needs no network and no credentials. A provides entry's revision is
the register's accepted revision; its schema_sha256 is the sha of the bytes actually shipped (ID 54).

Library only: imported by tools/office_release.py's build() on the build host (home), never by its installer.
"""
import hashlib
import json
import re
import sys
from pathlib import Path

import interfaces_manifest as manifest

DECLARED_NAME = 'interfaces.declared.json'
DECLARED_ROLES = {
    'provides': ('key', 'schema'),
    'consumes': ('key', 'min_revision'),
    'implements': ('key', 'revision'),
}
#: The register view states whose record is usable (r2, Neon MUST-1: an allowlist). keyed_entries gives a view the
#: record's acceptance state (keyed_entries.py:1723); 'draft-only', 'conflicted', 'malformed' and anything else are
#: not usable, even with a record dict.
USABLE_STATES = ('accepted', 'superseded')
SCHEMA_PATH = re.compile(r'contracts/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\Z', re.ASCII)
JSON_SCHEMA = 'application/schema+json'
OPENAPI = ('application/vnd.oai.openapi+json', 'application/vnd.oai.openapi')


class BuildRefusal(ValueError):
    """The release is not built: one line naming the key or the file."""


def canonical(document):
    return json.dumps(document, indent=1, sort_keys=True, ensure_ascii=False).encode('utf-8') + b'\n'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(raw, what):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError) as error:
        raise BuildRefusal('%s is not JSON (%s)' % (what, str(error)[:60]))


def _no_constant(text):
    raise ValueError('%s is not JSON here' % text)            # r2 (Neon NOTE): NaN and Infinity, as the parser


def _unique(pairs):
    seen = {}
    for name, value in pairs:
        if name in seen:
            raise ValueError('a name appears twice: %s' % name[:40])
        seen[name] = value
    return seen


def parse_declared(raw):
    """The committed declaration, strictly: the component and each role's entries."""
    document = _json(raw, DECLARED_NAME)
    if not isinstance(document, dict) or set(document) != {'schema_version', 'component', 'provides', 'consumes',
                                                           'implements'}:
        raise BuildRefusal('%s must hold exactly schema_version, component, provides, consumes, implements'
                           % DECLARED_NAME)
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        raise BuildRefusal('%s: schema_version must be 1' % DECLARED_NAME)
    if not isinstance(document['component'], str) or manifest.COMPONENT.match(document['component']) is None:
        raise BuildRefusal('%s: component must be a safe name' % DECLARED_NAME)
    for role, fields in DECLARED_ROLES.items():
        entries = document[role]
        if not isinstance(entries, list):
            raise BuildRefusal('%s: %s must be a list' % (DECLARED_NAME, role))
        seen = set()
        for index, entry in enumerate(entries):
            where = '%s %s[%d]' % (DECLARED_NAME, role, index)
            if not isinstance(entry, dict) or not set(fields) <= set(entry) <= set(fields) | {'note'}:
                raise BuildRefusal('%s: must hold %s, and an optional note' % (where, ', '.join(fields)))
            if not isinstance(entry['key'], str) or manifest.KEY.match(entry['key']) is None:
                raise BuildRefusal('%s: not a register key' % where)
            if entry['key'] in seen:
                raise BuildRefusal('%s: %s is listed twice' % (where, entry['key']))
            seen.add(entry['key'])
            if role == 'provides' and (not isinstance(entry['schema'], str) or SCHEMA_PATH.match(entry['schema']) is None
                                       or '..' in entry['schema'].split('/')):
                raise BuildRefusal('%s: schema must be a file path under contracts/' % where)
            for field in ('min_revision', 'revision'):
                if field in fields and (type(entry[field]) is not int or entry[field] < 1):
                    raise BuildRefusal('%s: %s must be a whole number from 1' % (where, field))
    return document


def parse_snapshot(raw):
    """{key: interface get view} from the saved register snapshot. Each key once; each view names its own key."""
    document = _json(raw, 'the register snapshot')
    if not isinstance(document, dict) or set(document) != {'schema_version', 'items'} \
            or type(document['schema_version']) is not int or document['schema_version'] != 1 \
            or not isinstance(document['items'], list):
        raise BuildRefusal('the register snapshot must be {"schema_version": 1, "items": [...]}')
    views = {}
    for index, view in enumerate(document['items']):
        key = view.get('key') if isinstance(view, dict) else None
        if not isinstance(key, str) or manifest.KEY.match(key) is None:
            raise BuildRefusal('register snapshot item %d is not an interface get answer' % index)
        record = view.get('record')
        if isinstance(record, dict) and record.get('key') != key:
            raise BuildRefusal('register snapshot item %d: its record is for another key' % index)
        if key in views:
            raise BuildRefusal('register snapshot: %s appears twice' % key)
        views[key] = view
    return views


def _record(views, key, role):
    """The accepted register record of ``key``, or a refusal naming it (ID 51: every entry names a register key)."""
    view = views.get(key)
    if view is None:
        raise BuildRefusal('%s (%s) is not in the register snapshot' % (key, role))
    record = view.get('record')
    if view.get('state') not in USABLE_STATES or not isinstance(record, dict):
        raise BuildRefusal('%s (%s) has no accepted record in the register' % (key, role))
    revision = record.get('revision')
    if type(revision) is not int or revision < 1:
        raise BuildRefusal('%s: the register record has no revision' % key)
    pin = record.get('schema')
    if not isinstance(pin, dict) or not isinstance(pin.get('sha256'), str) \
            or manifest.SHA256.match(pin['sha256']) is None:
        raise BuildRefusal('%s: the register record pins no schema sha' % key)
    return record


def _classifier():
    """interface_compatibility, from the tool's own checkout (the build host's kit; never the installer's)."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    import interface_compatibility
    return interface_compatibility


def prove_additive(pinned_bytes, shipped_bytes, media_type):
    """None when the shipped schema is proved additive over the pinned one; else the reason, in a few words.

    A JSON schema is compared in BOTH directions (interface_verification makes no one-direction claim); an OpenAPI
    document by its own comparison. Unknown is not additive."""
    if not isinstance(media_type, str):
        return 'the pin names no media type'                 # r2 (Neon MUST-2): was a TypeError traceback
    classifier = _classifier()
    if media_type == JSON_SCHEMA:
        directions = ('request', 'response')
    elif media_type in OPENAPI:
        directions = ('request',)
    else:
        return 'media type %s is not compared' % media_type[:40]
    for direction in directions:
        result = classifier.classify(pinned_bytes, shipped_bytes, media_type=media_type, direction=direction)
        if result.get('classification') != 'additive':
            return '%s is %s' % (direction, result.get('classification'))
    return None


def _provides(entry, record, shipped, pinned):
    key = entry['key']
    shipped_bytes = shipped(entry['schema'])
    if not isinstance(shipped_bytes, bytes):
        raise BuildRefusal('%s: the release does not ship %s' % (key, entry['schema']))
    pin = record['schema']
    if sha(shipped_bytes) != pin['sha256']:
        if 'note' not in entry:
            raise BuildRefusal('%s: shipped schema is not the register pin (no note)' % key)
        if pin.get('type') != 'repo-path' or not isinstance(pin.get('commit'), str) or not isinstance(pin.get('path'), str):
            raise BuildRefusal('%s: the pin is not in a repository; additive unproved' % key)
        pinned_bytes = pinned(pin['commit'], pin['path'])
        if not isinstance(pinned_bytes, bytes) or sha(pinned_bytes) != pin['sha256']:
            raise BuildRefusal('%s: pinned schema not in --repo; additive unproved' % key)
        reason = prove_additive(pinned_bytes, shipped_bytes, pin.get('media_type'))
        if reason is not None:
            raise BuildRefusal('%s: note, but not additive over the pin (%s)' % (key, reason))
    written = {'key': key, 'revision': record['revision'], 'schema_sha256': sha(shipped_bytes)}
    if 'note' in entry:
        written['note'] = entry['note']
    return written


def generate(declared_raw, snapshot_raw, commit, *, shipped, pinned, previous_raw=None, no_previous=False):
    """(bytes, document) of interfaces.json for the release built from ``commit``, or a BuildRefusal.

    ``shipped(path)`` returns the bytes of a file in the release's source (or None); ``pinned(commit, path)`` returns
    the bytes of a file in the source repository at another commit (or None). ``previous_raw`` is the previous
    candidate's interfaces.json; with none, ``no_previous`` must say so (ID 53: provides never regress)."""
    if (previous_raw is None) == (not no_previous):
        raise BuildRefusal('name the previous candidate (--previous-interfaces) or --no-previous-candidate')
    declared = parse_declared(declared_raw)
    views = parse_snapshot(snapshot_raw)
    document = {'schema_version': 1, 'component': declared['component'], 'release': commit,
                'provides': [], 'consumes': [], 'implements': []}
    for entry in declared['provides']:
        document['provides'].append(_provides(entry, _record(views, entry['key'], 'provides'), shipped, pinned))
    for entry in declared['consumes']:
        key = entry['key']
        if manifest.is_office(key):
            raise BuildRefusal('%s: a home release never consumes an office key' % key)
        record = _record(views, key, 'consumes')
        if entry['min_revision'] > record['revision']:
            raise BuildRefusal('%s: min_revision %d is above the register (%d)' % (key, entry['min_revision'],
                                                                                    record['revision']))
        document['consumes'].append(dict(entry))
    for entry in declared['implements']:
        record = _record(views, entry['key'], 'implements')
        if entry['revision'] > record['revision']:
            raise BuildRefusal('%s: revision %d is above the register (%d)' % (entry['key'], entry['revision'],
                                                                                record['revision']))
        document['implements'].append(dict(entry))
    if previous_raw is not None:
        try:
            previous = manifest.parse(previous_raw)
        except manifest.ManifestError as error:
            raise BuildRefusal('the previous candidate: %s' % error)
        kept = {entry['key'] for entry in document['provides']}
        for entry in previous['provides']:
            if entry['key'] in kept:
                continue
            view = views.get(entry['key'])
            record = view.get('record') if isinstance(view, dict) else None
            if not (isinstance(view, dict) and view.get('state') in USABLE_STATES and isinstance(record, dict)
                    and record.get('state') == 'retired'):
                raise BuildRefusal('%s: dropped from provides but not retired in the register' % entry['key'])
    raw = canonical(document)
    try:
        manifest.parse(raw)
    except manifest.ManifestError as error:                 # the generator's own output must be format v1
        raise BuildRefusal('generated interfaces.json is not format v1: %s' % error)
    return raw, document
