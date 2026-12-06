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
"""
import json
import re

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


def _no_float(text):
    _refuse('', 'numbers must be integers, not %s' % text[:20])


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
        document = json.loads(text, object_pairs_hook=_no_duplicate_names, parse_float=_no_float,
                              parse_constant=_no_constant)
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

