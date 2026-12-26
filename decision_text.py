"""The old words of a decision, and who asked for a change of them (kittrial-ebjl).

Two lists side by side, and no claim that the one explains the other:

* **versions**, from the tracker's own history (``bd history TASK --json``): title, description and acceptance as they
  were, uncut, each with its time, newest first. bd records no author for a version, so none is named.
* **requests**, from comments of the closed form ``Kind: decision-text-change-v1``: who asked, when, and for each of the
  three texts the digest before and after. The endpoint writes one before each real change of these texts on a decision.
  A request proves no change: bd may fail after it, and a change made past the kit has none.

Every version carries the digests of its three texts too, so a reader can compare the lists. The form is reserved
(reserved_comments): nobody writes it by hand, and it is no activity and no answer.
"""
import hashlib
import json
import re
from datetime import datetime, timezone

import field_history
import record_json
from field_history import FIELDS

PREFIX = 'Kind: decision-text-change-v1\n'
#: Bounds of one answer.
VERSIONS_MAX = 100
REQUESTS_MAX = 100
VERSIONS_BYTES = 1024 * 1024
#: Commits asked for, one read after the other while bd's answer passes ``VERSIONS_BYTES``; 0 is all of them. A comment
#: is a commit too, so a small history is read whole and only versions are counted.
READ_LIMITS = (0, 100, 20, 5)

VERSIONS_HEADING = ('The texts as the tracker kept them, newest first, each with the time it was first seen. The tracker '
                    'does not record who wrote a version.')
REQUESTS_HEADING = ('Asked for through the kit. It does not prove that the change was made, or by whom. A change made past '
                    'the kit has no entry here.')
OLDER_VERSIONS = ('Older versions exist and are not shown here. The oldest one shown may have had its words before the '
                  'time given.')
OLDER_REQUESTS = 'Older requests exist and are not shown here.'
NOT_KEPT = ('The text this decision has now is not among these versions: the tracker stopped keeping versions of it. '
            'Read the task itself for the text it has now.')
UNREAD = 'The versions could not be read just now.'

_DIGEST = re.compile(r'[0-9a-f]{64}')
#: What bd takes off both ends of a title before it stores it (Go's strings.TrimSpace). Python's strip() takes more.
_TITLE_SPACE = '\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000'
#: bd 1.2.2 stores no version of a row from the ``update`` on that carries one of these, whatever value the flag is given.
VERSION_ENDING_FLAGS = ('--no-history', '--history', '--ephemeral', '--persistent')
#: The two of them ``create`` takes. There the value counts: with ``=false`` bd keeps the versions of the new row.
UNKEPT_ROW_FLAGS = ('--no-history', '--ephemeral')
_TEXT_FLAGS = {'--title': 'title', '--description': 'description', '-d': 'description', '--body-file': 'description',
               '--acceptance': 'acceptance_criteria'}


class Refusal(ValueError):
    """The text was not changed: ``status`` is the answer for the web."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


# -- what is a decision --------------------------------------------------------------------------------------------
def stored_type(value):
    """The issue type bd stores for the name a caller gave: it takes ``dec`` and ``adr``, in any case, for ``decision``."""
    return 'decision' if isinstance(value, str) and value.lower() in ('dec', 'adr') else value


def is_decision(row):
    """Whether a row is a decision, by any name of the type."""
    import decision_attest
    return isinstance(row, dict) and decision_attest.is_decision(dict(row, issue_type=stored_type(row.get('issue_type'))))


# -- the texts and their digests -----------------------------------------------------------------------------------
def texts(row):
    return {name: row.get(name) if isinstance(row.get(name), str) else '' for name in FIELDS}


def digests(values):
    return {name: hashlib.sha256(values[name].encode('utf-8', 'surrogatepass')).hexdigest() for name in FIELDS}


# -- a request ----------------------------------------------------------------------------------------------------
def body(before, after):
    """The comment that asks for a change of a decision's texts from ``before`` to ``after``."""
    old, new = digests(before), digests(after)
    return PREFIX + json.dumps({'schema_version': 1, 'fields': {name: {'before': old[name], 'after': new[name]}
                                                                for name in FIELDS}},
                               sort_keys=True, separators=(',', ':'))


def parse(text):
    """The ``fields`` of a request, or None for any other text."""
    if not isinstance(text, str) or not text.startswith(PREFIX):
        return None
    try:
        record = record_json.loads(text[len(PREFIX):])
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or set(record) != {'schema_version', 'fields'} \
            or type(record['schema_version']) is not int or record['schema_version'] != 1:
        return None
    fields = record['fields']
    if not isinstance(fields, dict) or set(fields) != set(FIELDS):
        return None
    for pair in fields.values():
        if not isinstance(pair, dict) or set(pair) != {'before', 'after'} \
                or not all(isinstance(value, str) and _DIGEST.fullmatch(value) for value in pair.values()):
            return None
    return fields


def text_change(args, attachments=None):
    """What an ``update`` would write into the three texts, or None when it writes none of them and ends no versions.

    ``{'texts': {field: text as bd stores it}, 'stdin', 'ends_versions', 'type', 'add', 'remove', 'set'}``. A call that
    bd does not carry out (help, read-only) writes nothing. Flags are read by the kit's one structural scan, labels by
    its reader of bd's list values."""
    from http_authority import _asks_for_help
    from raw_lifecycle import labels
    from reserved_comments import _bd_scan, _parse_go_bool, expand_bd_attachments
    if not isinstance(args, list) or not args or args[0] != 'update':
        return None
    expanded = expand_bd_attachments(args, attachments or {})
    flags, _operands, _unknown = _bd_scan(expanded, 'update')
    readonly = [value for name, value in flags if name == '--readonly']
    if _asks_for_help(expanded) or (readonly and _parse_go_bool(readonly[-1]) is not False):
        return None
    change = {'texts': {}, 'stdin': False, 'ends_versions': [], 'type': None, 'add': [], 'remove': [], 'set': None}
    for name, value in flags:
        if name in _TEXT_FLAGS and isinstance(value, str):
            field = _TEXT_FLAGS[name]
            change['texts'][field] = value.strip(_TITLE_SPACE) if field == 'title' else value
        elif name == '--stdin':
            change['stdin'] = _parse_go_bool(value) is not False
        elif name in VERSION_ENDING_FLAGS:
            change['ends_versions'].append(name)
        elif name in ('--type', '-t'):
            change['type'] = stored_type(value)
        elif name in ('--add-label', '--remove-label'):
            change['add' if name == '--add-label' else 'remove'] += labels(value)
        elif name == '--set-labels':
            change['set'] = (change['set'] or []) + labels(value)
    return change if change['texts'] or change['stdin'] or change['ends_versions'] else None


def concerns_decision(row, change):
    """Whether the row is a decision before the write or after it."""
    kept = list(row.get('labels') or []) if change['set'] is None else change['set']
    after = dict(row, labels=[label for label in kept + change['add'] if label not in change['remove']],
                 issue_type=row.get('issue_type') if change['type'] is None else change['type'])
    return is_decision(row) or is_decision(after)


def _read_again(run, ids):
    """The named rows with their comments, read inside the write, in the order asked for."""
    rows = record_json.loads(run(['show', *ids, '--include-comments', '--json']))
    rows = {row.get('id'): row for row in (rows if isinstance(rows, list) else [rows]) if isinstance(row, dict)}
    if set(rows) != set(ids):
        raise ValueError('the answer does not hold the rows asked for')
    return [rows[issue] for issue in ids]


def _parent_labels(run, parent):
    """The labels a new row takes from its parent, which may be named by a part of its id."""
    rows = record_json.loads(run(['show', parent, '--json']))
    rows = rows if isinstance(rows, list) else [rows]
    if len(rows) != 1 or not isinstance(rows[0], dict) or not rows[0].get('id'):
        raise ValueError('the answer is not one row')
    return list(rows[0].get('labels') or [])


def _refuse_new_decision(run, args, attachments):
    """Refuse a ``create`` of a decision that bd would keep no versions of.

    The parent is read only when such a flag is on and nothing in the call itself makes the row a decision. A dry run is
    refused like the call it stands for."""
    from http_authority import _asks_for_help
    from raw_lifecycle import labels
    from reserved_comments import _bd_scan, _true_flag, expand_bd_attachments
    expanded = expand_bd_attachments(args, attachments or {})
    flags, _operands, _unknown = _bd_scan(expanded, 'create')
    ending = [name for name in UNKEPT_ROW_FLAGS if _true_flag(flags, name)]
    if not ending or _asks_for_help(expanded) or _true_flag(flags, '--readonly'):
        return
    new, parent = {'issue_type': 'task', 'labels': []}, None
    for name, value in flags:
        if name in ('--type', '-t'):
            new['issue_type'] = value
        elif name in ('--labels', '--label', '-l'):
            new['labels'] += labels(value)
        elif name == '--parent':
            parent = value
    if not is_decision(new) and parent and not _true_flag(flags, '--no-inherit-labels'):
        try:
            new['labels'] += _parent_labels(run, parent)
        except Exception:  # noqa: BLE001 - whatever went wrong, nothing has been written
            raise Refusal(503, 'The parent of the new task could not be read, so whether it would be a decision is not '
                               'known. Nothing was written; try again shortly.') from None
    if is_decision(new):
        raise Refusal(422, 'Refusing create %s for a decision: the tracker would keep no versions of it, so its old words '
                           'could never be read. Create it without that flag. Nothing was written.' % ending[0])


def ask(run, args, attachments, named):
    """Write one request for each named decision whose text this update really changes, before bd is asked to change it.

    First it refuses every write that would leave a decision without versions: an ``update`` with one of
    ``VERSION_ENDING_FLAGS``, whether it changes a text or not, and a ``create`` with one of ``UNKEPT_ROW_FLAGS``.

    ``run(argv)`` gives bd's standard output or raises; ``named`` are the rows the write names. Returns the ids asked
    for. Raises ``Refusal`` when the text must stay as it is: nothing has been changed then, and only a request that was
    already written stays. Called under the project's lock, after every guard."""
    if isinstance(args, list) and args[:1] == ['create']:
        _refuse_new_decision(run, args, attachments)
        return []
    change = text_change(args, attachments)
    if change is None:
        return []
    ids = list(dict.fromkeys(row['id'] for row in named or [] if concerns_decision(row, change)))
    if ids and change['ends_versions']:
        raise Refusal(422, 'Refusing update %s on the decision %s: the tracker would stop keeping versions of it for good, '
                           'whatever value the flag has, so its old words could not be read after the next change. Leave '
                           'the flag out. Nothing was written.' % (change['ends_versions'][0], ids[0]))
    if not ids:
        return []
    if change['stdin']:
        raise Refusal(422, 'Refusing update --stdin on the decision %s: the new text is not known here, so the change could '
                           'not be recorded. Give it with --description or --body-file. Nothing was written.' % ids[0])
    try:
        rows = _read_again(run, ids)
    except Exception:  # noqa: BLE001 - whatever went wrong, nothing has been written
        raise Refusal(503, 'The decision could not be read before the change. Nothing was written; try again '
                           'shortly.') from None
    wanted = []
    for row in rows:
        before = texts(row)
        after = dict(before, **change['texts'])
        if after != before:
            wanted.append((row['id'], body(before, after)))
    for issue, text in wanted:
        try:
            comment = record_json.loads(run(['comments', 'add', issue, text, '--json']))
            if not isinstance(comment, dict) or not comment.get('id'):
                raise ValueError('no comment id')
        except Exception:  # noqa: BLE001 - the text is not changed without its request, whatever went wrong
            raise Refusal(503, 'The request to change the text of the decision %s could not be recorded, so the text was '
                               'not changed. Try again shortly.' % issue) from None
    return [issue for issue, _text in wanted]


# -- reading ------------------------------------------------------------------------------------------------------
def requests(row, limit=REQUESTS_MAX):
    """``(items, older)``: the newest requests on a row, newest first, and whether older ones were left out."""
    found = []
    for position, comment in enumerate(row.get('comments') or []):
        fields = parse(comment.get('text')) if isinstance(comment, dict) else None
        if fields is None:
            continue
        try:
            moment = field_history.commit_moment(comment.get('created_at'))
        except (ValueError, TypeError):
            moment = datetime.min.replace(tzinfo=timezone.utc)
        found.append((moment, position, {'asked_by': comment.get('author'), 'asked_at': comment.get('created_at'),
                                         'comment_id': str(comment.get('id')), 'fields': fields}))
    found.sort(key=lambda item: item[:2], reverse=True)
    return [item[2] for item in found[:limit]], len(found) > limit


def versions(commits, older=False):
    """``(items, older)`` from ``[(moment, texts)]``, newest first: one item for each text, at the oldest commit that had it.

    At most ``VERSIONS_MAX`` items and ``VERSIONS_BYTES`` of text; the newest is always there, and whole."""
    from activity import utc_text
    runs = []
    for moment, values in commits:
        if runs and runs[-1][1] == values:
            runs[-1][0] = moment
        else:
            runs.append([moment, values])
    items, size = [], 0
    for moment, values in runs:
        item = dict(values, at=utc_text(moment), sha256=digests(values))
        size += len(json.dumps(item, ensure_ascii=False).encode('utf-8', 'surrogatepass'))
        if items and (len(items) == VERSIONS_MAX or size > VERSIONS_BYTES):
            return items, True
        items.append(item)
    return items, older


def read_versions(read):
    """``versions`` from bd. ``read(limit, max_bytes)`` gives the text of ``bd history`` or raises ``TooLarge``."""
    older = False
    for limit in READ_LIMITS:
        try:
            return versions(_commits(read(limit, VERSIONS_BYTES)), older)
        except field_history.TooLarge:
            older = True
    # Even a few commits are over the bound: the newest one is shown all the same, and alone.
    commits = _commits(read(2, None))
    return versions(commits[:1], len(commits) > 1)


def _commits(text):
    if record_json.loads(text) is None:
        return []                      # bd's answer for a row it keeps no versions of
    commits = field_history.parse(text)
    if commits is None:
        raise ValueError('the tracker history was not in the expected form')
    return commits


def answer(row, read):
    """Both lists for one decision. ``read()`` gives ``(items, older)``; when it fails, the requests are shown alone."""
    try:
        shown, older = read()
        note = OLDER_VERSIONS if older else None
        kept = bool(shown) and shown[0]['sha256'] == digests(texts(row))
        if not kept:
            note = ' '.join(filter(None, (NOT_KEPT, note)))
    except Exception:  # noqa: BLE001 - one unreadable history must not take the task's own read down
        shown, older, note = [], None, UNREAD
    asked, more = requests(row)
    return {'schema_version': 1, 'task': row.get('id'),
            'versions_heading': VERSIONS_HEADING, 'versions': shown, 'older_versions_exist': older, 'versions_note': note,
            'requests_heading': REQUESTS_HEADING, 'requests': asked, 'older_requests_exist': more,
            'requests_note': OLDER_REQUESTS if more else None}
