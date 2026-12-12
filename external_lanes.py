"""The operator-kept list of external file-route lanes (kittrial-5bb.668; the PM's Q3, 2026-12-06).

One file per project, `external-lanes.json`:

    {"schema_version": 1,
     "lanes": {"zcbuild": {"vendor": "zai", "model_family": "glm"}, ...},
     "audit": [{"actor", "at", "action", "name", "before", "after"}, ...]}

A contribution CARRIED for an external builder names its builder lane from this list, and the approval of a carried
contribution names its reviewer lane from it; the vendor and model family come from the list, never from the
contribution. Only an operator changes the list (`admin.py external-lanes`), and every change is audited here. An
absent file is an empty list; anything else that is not this shape fails closed (LanesUnreadable).

Library only (no __main__).
"""
import json
import re

import record_json

FILE = 'external-lanes.json'
NAME = re.compile(r'[a-z][a-z0-9_-]{0,63}\Z', re.ASCII)
TOKEN = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z', re.ASCII)
ADD = 'an operator must add it: admin.py external-lanes set --project PROJECT --name %s --vendor V --model-family F'


class LanesUnreadable(ValueError):
    """external-lanes.json exists but is not the list: every carried write fails closed."""


class UnknownLane(ValueError):
    """A lane that is not on the list."""


def valid_name(value, what='lane'):
    if not isinstance(value, str) or NAME.match(value) is None:
        raise ValueError('%s must be a lane name: lowercase letters, digits, - and _, 1-64 characters' % what)
    return value


def valid_token(value, what):
    if not isinstance(value, str) or TOKEN.match(value) is None:
        raise ValueError('%s must be lowercase letters, digits, ., - and _, 1-64 characters' % what)
    return value


def _unique(pairs):
    found = {}
    for name, value in pairs:
        if name in found:
            raise ValueError('%s is given twice' % name)
        found[name] = value
    return found


def parse(text):
    """The whole document, validated; raises LanesUnreadable."""
    try:
        # r2 (Neon 1): record_json (bounded nesting), and a name given twice is refused: the last must not win.
        document = record_json.loads(text, object_pairs_hook=_unique)
    except ValueError:
        raise LanesUnreadable('%s is not JSON, or names a key twice' % FILE) from None
    if not isinstance(document, dict) or set(document) != {'schema_version', 'lanes', 'audit'} \
            or document['schema_version'] != 1 or type(document['schema_version']) is not int \
            or not isinstance(document['lanes'], dict) or not isinstance(document['audit'], list):
        raise LanesUnreadable('%s is not {"schema_version": 1, "lanes": {...}, "audit": [...]}' % FILE)
    for name, entry in document['lanes'].items():
        try:
            valid_name(name)
            if not isinstance(entry, dict) or set(entry) != {'vendor', 'model_family'}:
                raise ValueError('lane %s must hold exactly vendor and model_family' % name)
            valid_token(entry['vendor'], 'vendor')
            valid_token(entry['model_family'], 'model family')
        except ValueError as error:
            raise LanesUnreadable('%s: %s' % (FILE, error)) from None
    return document


def read_document(project_dir):
    """The document, or an empty one when the file is absent."""
    path = project_dir / FILE
    if not path.exists():
        return {'schema_version': 1, 'lanes': {}, 'audit': []}
    if path.is_symlink() or not path.is_file():
        raise LanesUnreadable('%s is not a regular file' % FILE)
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise LanesUnreadable('%s cannot be read' % FILE) from None
    return parse(text)


def load(project_dir):
    """{name: {"vendor", "model_family"}} of the project's listed lanes."""
    return read_document(project_dir)['lanes']


def lookup(lanes, name):
    """The stamped form {"lane", "vendor", "model_family"} of a listed lane, or UnknownLane naming the operator
    action."""
    valid_name(name)
    entry = lanes.get(name) if isinstance(lanes, dict) else None
    if not isinstance(entry, dict):
        raise UnknownLane('lane %s is not on the external lane list; %s' % (name, ADD % name))
    return {'lane': name, 'vendor': entry['vendor'], 'model_family': entry['model_family']}
