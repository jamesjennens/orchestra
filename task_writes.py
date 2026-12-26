"""The per-project setting ``task_writes`` (kittrial-ebjl): who may write to a task.

``open`` is today's behaviour: any member who may write tasks writes to any task. ``held`` is for a kit that lets
only the holder of a task and the coordinators close it, move it or write its checkpoint. **This kit has no such
guard** (:data:`HAS_GUARD`), so the setting is only stored, shown and carried by a backup: nothing that writes a
task asks for it, and ``held`` cannot be set, because nobody may believe that a project is protected while it is not.

The setting lives in ``<project>/.task-writes.json``, beside ``.claiming.json`` and built like it: outside the
tracker, so it is read fresh each time, with who set it, when, by which route (``web`` or ``host``), and a bounded
history. No file reads as ``open``. A file that is not a valid record reads as ``held``: a damaged setting must not
open a project that was closed. A file that says ``held``, or a damaged one, can come from the backup of a newer
kit; it is kept as it is, and every answer that shows it says that it is not enforced by this kit.

A backup carries the file's own bytes, valid or not, so a restore brings back exactly what was there.
"""
import base64
import datetime
import json
import os
from pathlib import Path

import record_json

FILENAME = '.task-writes.json'
SCHEMA_VERSION = 1
VALUES = ('open', 'held')
DEFAULT = 'open'
#: The value a damaged record reads as: the strict one.
DAMAGED = 'held'
HISTORY_LIMIT = 20
MAX_TEXT = 200
FIELDS = ('task_writes', 'set_by', 'set_at', 'set_via')

#: Whether this kit checks who writes to a task. The slice that brings the guard turns it.
HAS_GUARD = False
HELD_REFUSAL = 'This kit does not check who writes to a task yet, so the setting cannot be switched to held.'


def path(project_dir):
    """The setting file's path inside a project directory."""
    return Path(project_dir) / FILENAME


def refusal(value):
    """Why ``value``, one of :data:`VALUES`, cannot be set with this kit; None when it can."""
    return HELD_REFUSAL if value == 'held' and not HAS_GUARD else None


def _text(value):
    return value.strip()[:MAX_TEXT] if isinstance(value, str) and value.strip() else None


def _entry(record):
    """The bounded public shape of one setting, never an arbitrary payload."""
    return dict({key: _text(record.get(key)) for key in FIELDS}, task_writes=record.get('task_writes'))


def _valid(record):
    return (isinstance(record, dict)
            and type(record.get('schema_version')) is int and record['schema_version'] == SCHEMA_VERSION
            and record.get('task_writes') in VALUES
            and all(_text(record.get(key)) for key in ('set_by', 'set_at', 'set_via'))
            and (record.get('previous') is None or isinstance(record['previous'], dict))
            and isinstance(record.get('history', []), list)
            and all(isinstance(item, dict) and item.get('task_writes') in VALUES for item in record.get('history', [])))


def _once(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('a field is given twice')
    return fields


def _parse(raw):
    """The file's bytes as JSON, or None (never a valid record) for what is not JSON that can be written again."""
    try:
        record = record_json.loads(raw.decode('utf-8'), object_pairs_hook=_once)
        json.dumps(record, ensure_ascii=False).encode('utf-8')
    except (ValueError, RecursionError):
        return None
    return record


def default():
    """The answer for a project where nobody set it."""
    return {'task_writes': DEFAULT, 'set_by': None, 'set_at': None, 'set_via': None, 'previous': None,
            'history': [], 'source': 'default'}


def shown(record):
    """What every reader answers for a stored ``record``.

    ``source`` is ``record``, or ``damaged`` when it is not a valid one (``default`` is said by the reader that found
    nothing). ``warning`` is there when the record is damaged, or is not enforced by this kit.
    """
    if _valid(record):
        result = _entry(record)
        result['previous'] = _entry(record['previous']) if record.get('previous') else None
        result['history'] = [_entry(item) for item in record.get('history', [])][-HISTORY_LIMIT:]
        result['source'] = 'record'
        if result['task_writes'] == 'held' and not HAS_GUARD:
            result['warning'] = ("The setting task_writes is 'held', but it is not enforced by this kit: "
                                 'this kit does not check who writes to a task.')
        return result
    warning = "The setting task_writes in %s is not a valid record, so it reads as 'held'" % FILENAME
    if not HAS_GUARD:
        warning += ', which is not enforced by this kit'
    return dict(default(), task_writes=DAMAGED, source='damaged', warning=warning + '. Set it again to repair it.')


def read(project_dir):
    """The setting as a public block: no file is ``open``, and one that cannot be read is ``held``."""
    from regular_file import read_regular_text
    try:
        raw = read_regular_text(path(project_dir), raw=True)
    except FileNotFoundError:
        return default()
    except (OSError, ValueError):
        return shown(None)
    return shown(_parse(raw))


def new_record(current, value, actor, via='host', at=None):
    """The record that replaces ``current`` (as :func:`shown` gives it), or ``ValueError``."""
    if value not in VALUES:
        raise ValueError("The setting task_writes must be 'open' or 'held'")
    if refusal(value):
        raise ValueError(refusal(value))
    if not _text(actor):
        raise ValueError('Setting task_writes needs the actor who sets it')
    previous = {key: current[key] for key in FIELDS} if current['source'] == 'record' else None
    history = current['history'] + ([previous] if previous else [])
    return {'schema_version': SCHEMA_VERSION, 'task_writes': value, 'set_by': _text(actor),
            'set_at': _text(at) or datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'set_via': _text(via) or 'host', 'previous': previous, 'history': history[-HISTORY_LIMIT:]}


def write(project_dir, value, actor, via='host', at=None):
    """Set ``value``, atomically. The caller holds the project's coordination lock."""
    record = new_record(read(project_dir), value, actor, via, at)
    from coordination import atomic
    atomic(path(project_dir), record)
    return shown(record)


# ------------------------------------------------------------------ backup and restore
def backup_record(project_dir):
    """The entry a coordination backup carries, or None when there is no file: the file's own bytes.

    They are carried without being judged, as ``{"text"}``, or ``{"base64"}`` when they are not UTF-8. So a record of
    a newer kit and a damaged one come back as they were, and neither stops a backup.
    """
    from regular_file import read_regular_text
    try:
        raw = read_regular_text(path(project_dir), raw=True)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError('The task-writes setting file cannot be read: %s' % error) from None
    try:
        return {'text': raw.decode('utf-8')}
    except UnicodeError:
        return {'base64': base64.b64encode(raw).decode('ascii')}


def restore_bytes(entry):
    """The bytes a backup entry stands for; ``ValueError`` for what :func:`backup_record` could not have made."""
    try:
        if isinstance(entry, dict) and set(entry) == {'text'} and isinstance(entry['text'], str):
            return entry['text'].encode('utf-8')
        if isinstance(entry, dict) and set(entry) == {'base64'} and isinstance(entry['base64'], str):
            return base64.b64decode(entry['base64'], validate=True)
    except ValueError:
        pass
    raise ValueError('Invalid task-writes backup')


def restore_write(project_dir, entry):
    """Write a backup entry back, byte for byte."""
    raw = restore_bytes(entry)
    target = path(project_dir)
    temporary = target.with_suffix('.tmp')
    temporary.write_bytes(raw)
    os.replace(temporary, target)
