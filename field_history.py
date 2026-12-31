"""Which task fields changed since a checkpoint, from the tracker's own database
(kittrial-5bb.354, kittrial-jze1).

A checkpoint records no copy of the task's title, description or acceptance, and its
activity cursor hashes them together with the status, assignee and labels, so the kit
alone cannot tell a description edit from a claim. The tracker's database can, in one
read-only client:

- **What changed, and the old value:** the task's row in the newest commit at or before
  the checkpoint's time (``dolt_log``) against the working set (``dolt_diff``). The
  values are compared in the database, whole; only the first characters the page shows
  and the length come back, so a long value or a long past costs no more to read.
- **When, and how often:** bd's own table ``events``, the entries for this task after the
  checkpoint whose ``new_value`` names the field. The time is the first 48 bits of the
  entry's id (UUID version 7: milliseconds, UTC); ``created_at`` is local time marked as
  UTC and gives no time. No entry (a change by plain SQL), or one with an id of another
  version that is not surely before the checkpoint: ``changed_at`` and ``edits`` are null
  and the change is still shown. Such an entry is surely before it when ``created_at`` is
  more than a day before it (no time zone is further from UTC); no date, or the zero date,
  says nothing.

What it does NOT record is WHO made a write: every commit's committer is ``beads``, so a
field change is reported with ``author: null``, never with a guessed author. A commit at
the checkpoint's time counts as before it, an entry at that millisecond too.

Only the 'changes since your checkpoint' section reads this, on brief and the web task
read, never on a wait or next poll, and only when the checkpoint's cursor is stale. A read
that fails, or a past that does not reach back to the checkpoint, says so instead of guessing.
"""
from datetime import datetime, timedelta, timezone

#: The three fields this section and the marker watch. Never status, assignee,
#: priority, notes or labels: a claim is not a change the agent must read.
FIELDS = ('title', 'description', 'acceptance_criteria')
#: Each value is clipped to this many characters.
VALUE_CHARS = 300
UNKNOWN_NOTE = ('Which task fields changed could not be determined (%s); read the task itself '
                'with show for its current title, description and acceptance.')
WHO_NOTE = 'who made the change is not recorded'
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
#: bd's entry ids of version 7. Any other id has no time this read trusts.
_V7 = ("LOWER(`id`) REGEXP '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}$'")
_MOMENT = 'CONCAT(LEFT(LOWER(`id`), 8), SUBSTRING(LOWER(`id`), 10, 4))'


def _escaped(value):
    """How many characters briefing.plain_text turns into a six-character escape, counted in the database."""
    from briefing import CONTROL_TEXT_RE
    pattern = ''.join(c if c == '-' else '\\\\x{%x}' % ord(c) for c in CONTROL_TEXT_RE.pattern[1:-1])
    return "CHAR_LENGTH(%s) - CHAR_LENGTH(REGEXP_REPLACE(%s, '[%s]', ''))" % (value, value, pattern)


def query(database, task, stamp):
    """One read-only transaction: the commit, the task's diff against the working set, the entries."""
    import agent_page_direct as direct
    database = direct._name(database)
    if not isinstance(task, str) or not direct.ISSUE_ID.fullmatch(task):
        raise ValueError('Invalid task')
    at = stamp.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.%f')
    after = '%012x' % ((stamp - _EPOCH) // timedelta(milliseconds=1))
    fields = []
    for f in FIELDS:
        old = "COALESCE(`from_%s`, '')" % f
        same = "%s = COALESCE(`to_%s`, '')" % (old, f)
        fields.append("'%s', JSON_OBJECT('same', %s, 'head', IF(%s, NULL, LEFT(%s, %d)), 'chars', CHAR_LENGTH(%s), "
                      "'escaped', IF(%s, NULL, %s))" % (f, same, same, old, VALUE_CHARS, old, same, _escaped(old)))
    unsure = "NOT (%s) AND COALESCE(`created_at` >= '%s' OR `created_at` < '1000-01-01 00:00:00', 1)" % (
        _V7, (stamp.astimezone(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S'))
    names = "CASE WHEN JSON_VALID(`new_value`) THEN JSON_CONTAINS_PATH(`new_value`, 'one', '$.%s') ELSE 0 END = 1"
    later = '%s AND %s > \'%s\'' % (_V7, _MOMENT, after)
    entries = ' UNION ALL '.join(
        "SELECT '%s' AS f, COUNT(CASE WHEN %s THEN 1 END) AS o, COUNT(CASE WHEN %s THEN 1 END) AS n, "
        "MAX(CASE WHEN %s THEN %s END) AS l FROM `events` WHERE `issue_id` = '%s' AND %s"
        % (f, unsure, later, later, _MOMENT, task, names % f) for f in FIELDS)
    return ('START TRANSACTION READ ONLY;\nUSE `%s`;\n' % database +
            "SET @at = COALESCE((SELECT `commit_hash` FROM `dolt_log` WHERE `date` <= '%s' "
            "ORDER BY `date` DESC LIMIT 1), 'WORKING');\n" % at +
            "SELECT 'f/at' AS q, JSON_ARRAYAGG(JSON_OBJECT('commit', @at)) AS j FROM DUAL;\n"
            "SELECT 'f/diff' AS q, COALESCE((SELECT JSON_ARRAYAGG(JSON_OBJECT('type', `diff_type`, %s)) "
            "FROM dolt_diff(@at, 'WORKING', 'issues') WHERE `to_id` = '%s' OR `from_id` = '%s'), JSON_ARRAY()) AS j "
            "FROM DUAL;\n"
            % (', '.join(fields), task, task) +
            "SELECT 'f/events' AS q, JSON_ARRAYAGG(JSON_OBJECT('field', f, 'other', o, 'edits', n, 'last', l)) AS j "
            "FROM (%s) x;\nCOMMIT;\n" % entries)


def read(root, project, task, stamp):
    """The answer of :func:`query` for ``project``'s own database, through the kit's one direct client."""
    from pathlib import Path
    import agent_page_direct as direct
    import briefing
    root = Path(root)
    database = direct.project_database(root, project)
    if direct.database_owners(root).get(database) != [project]:
        raise ValueError('The database is not this project\'s alone')
    return direct.run_batch(root, query(database, task, stamp), timeout=briefing.DIRECT_TASK_READ_SECONDS)


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError('Not a count')
    return value


def changes(reader, task, row, checkpoint_timestamp):
    """``(fields, unknown_note)``: the changed fields since the checkpoint, or why not known.

    ``reader(task, moment)`` is :func:`read` for the caller's project. ``fields`` is a list
    of ``{field, author, changed_at, edits, current, previous, previous_recorded, note}``;
    ``unknown_note`` is None when the reading is exact.
    """
    from activity import parse_moment, utc_text
    from briefing import clip, plain_text
    try:
        stamp = parse_moment(checkpoint_timestamp, 'checkpoint timestamp')
    except (ValueError, TypeError):
        return [], UNKNOWN_NOTE % 'the checkpoint has no readable time'
    try:
        answer = reader(task, stamp)
    except Exception:       # noqa: BLE001 - the database down, a refused read, an unreadable answer
        return [], UNKNOWN_NOTE % 'the tracker history could not be read'
    try:
        [at] = answer['f/at']
        diff = answer['f/diff']
        entries = {e['field']: e for e in answer['f/events']}
        if not isinstance(at['commit'], str) or len(diff) > 1 or sorted(entries) != sorted(FIELDS):
            raise ValueError('Unexpected answer')
        if at['commit'] == 'WORKING' or (diff and diff[0]['type'] == 'added'):
            return [], UNKNOWN_NOTE % 'the tracker history does not reach back to the checkpoint'
        if diff and diff[0]['type'] != 'modified':
            raise ValueError('Unexpected diff')
        found = []
        for name in FIELDS:
            value = diff[0][name] if diff else {'same': True}
            if value['same'] is True:
                continue
            if value['same'] is not False or not isinstance(value['head'], str):
                raise ValueError('Unexpected value')
            shown = len(plain_text(value['head'])[:VALUE_CHARS])
            hidden = _count(value['chars']) + 5 * _count(value['escaped']) - shown
            entry = entries[name]
            last = entry['last']
            timed = _count(entry['other']) == 0 and _count(entry['edits']) > 0
            if timed and not (isinstance(last, str) and len(last) == 12):
                raise ValueError('Unexpected entry')
            found.append({'field': name, 'author': None,
                          'changed_at': utc_text(_EPOCH + timedelta(milliseconds=int(last, 16))) if timed else None,
                          'edits': entry['edits'] if timed else None,
                          'current': clip(plain_text(str(row.get(name) or '')), VALUE_CHARS),
                          'previous': {'text': plain_text(value['head'])[:VALUE_CHARS], 'omitted_chars': max(0, hidden)},
                          'previous_recorded': True, 'note': WHO_NOTE})
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return [], UNKNOWN_NOTE % 'the tracker history was not in the expected form'
    return found, None
