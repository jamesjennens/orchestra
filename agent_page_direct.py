"""kittrial-5bb.592 r5: the Agents page's bounded read, straight from the tracker's Dolt server.

Plan v2, VERIFIED 2026-12-03 14:53Z (V1-V6), under PM decision 01a23c55-2fe9 (a-f) and ruling R1-R5 (15:33Z).

The page used to run one `work` endpoint process per project, and each re-exported the WHOLE project (`bd export
--all`: 108 MB, 5.4 s for a 9,732-task project) to keep the few open rows. This module reads only the rows the queue
can keep, for every authorized project, in ONE read-only `dolt sql` process per request. The queue rules are not
re-implemented: the rows it returns have the shape `bd export` writes, and they go through the same work functions.

This file holds the pure parts: the SQL batch, the answer parser, and the row assembly. Running the batch, the index
and the fallback are below them.

Safety (PM a-f, V1-V6):
- **(a) Read-only.** Every statement is inside START TRANSACTION READ ONLY ... COMMIT. A write in it is refused by
  dolt (Error 1792, measured). The kit connects as dolt root, so this transaction is the only write guard here.
- **(b, V2) Authorization and SQL text.** Only the caller's already-authorized projects are given, chosen before any
  SQL. Their database names are validated here (DATABASE_NAME), and so are the index's ids and time. No request value
  reaches the SQL text; statuses and kinds are constants.
- **The SQL contract (PM ruling (b), 2026-12-04 23:38Z):** literals are allow-listed, not bound, because the dolt CLI
  has no bound parameters. Every value formatted into the SQL text passes one of three ASCII-only fullmatch patterns
  (DATABASE_NAME, ISSUE_ID, SECOND), whose characters cannot hold a quote, a backslash, ';', a newline or NUL, and it
  is validated in the same function that formats it. A value that does not match is refused before any dolt process.
- **(V3, f) The password** goes only through DOLT_CLI_PASSWORD in the environment, as admin.sql does: never on argv,
  never in the SQL, never in an error or a log.
- **(e) Any error is a fallback.** The project then takes the `work` path and the page says complete:false.
- **Supported versions (r7).** The tables read and the row shape are pinned to bd 1.2.2 with dolt 2.2.0 by
  tests/test_agent_page_direct_contract_592.py. Before either is upgraded that test is run; if it fails, the
  deployment sets ``"agents_page_direct_read": false`` in deployment.private.json (``enabled``), and every project
  takes the work path until the read is re-measured.
"""
import json
import os
import re

#: A dolt database name: a lowercase letter, then 1 to 63 of [a-z0-9_] (MySQL's 64-character limit; the kit's own
#: project names are shorter, admin.validate_name, and bd may add '_'). ASCII only (PM ruling (b)).
DATABASE_NAME = re.compile(r'[a-z][a-z0-9_]{1,63}', re.ASCII)
#: A tracker issue id: '<prefix>-<suffix>', the suffix one or more hyphen-separated segments (bd's own merge slot is
#: 'pp-merge-slot'), with optional '.<n>' children (event rows are '<task>.<n>'). ASCII letters, digits, '_', '-' and
#: '.' only, so a quote, a backslash, ';', a newline or NUL never matches.
#: The kit's documented bound on a task id (lane_state.TASK_ID: 1 + 160 characters), applied in the pattern itself
#: (r8, codexrev 5), so a valid-shaped id of 162 characters never reaches the SQL.
ISSUE_ID_MAX = 161
ISSUE_ID = re.compile(r'(?=.{1,%d}\Z)[a-z][a-z0-9_]*-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:\.[0-9]+)*' % ISSUE_ID_MAX,
                      re.ASCII)
#: The index time as the database prints it, to the second. ASCII only: without re.ASCII, \d matches e.g. U+0663.
SECOND = re.compile(r'\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01]) ([01]\d|2[0-3]):[0-5]\d:[0-5]\d', re.ASCII)
#: The batch clock as dolt prints UTC_TIMESTAMP(6): a SECOND, then an optional fraction of up to six digits.
CLOCK = re.compile(SECOND.pattern + r'(?:\.[0-9]{1,6})?', re.ASCII)
#: The only server the direct client connects to (dolt_argv), and so the only registered host a project may name to be
#: read directly (r7, codexrev 1); the kit registers its projects on it (admin: bd init --server-host 127.0.0.1).
LOCAL_SERVER_HOST = '127.0.0.1'

#: The columns of `issues` the rows carry: every column of bd 1.2.2's table except two internal ones that `bd export`
#: never writes (content_hash, is_blocked). The schema contract test pins this list against the pinned bd (c).
ISSUE_COLUMNS = (
    'id', 'title', 'description', 'design', 'acceptance_criteria', 'notes', 'status', 'priority', 'issue_type',
    'assignee', 'estimated_minutes', 'created_at', 'created_by', 'owner', 'updated_at', 'closed_at',
    'closed_by_session', 'external_ref', 'spec_id', 'compaction_level', 'compacted_at', 'compacted_at_commit',
    'original_size', 'sender', 'ephemeral', 'wisp_type', 'pinned', 'is_template', 'mol_type', 'work_type',
    'source_system', 'metadata', 'source_repo', 'close_reason', 'event_kind', 'actor', 'target', 'payload',
    'await_type', 'await_id', 'timeout_ns', 'waiters', 'hook_bead', 'role_bead', 'agent_state', 'last_activity',
    'role_type', 'rig', 'due_at', 'defer_until', 'no_history', 'started_at')
ISSUE_INTERNAL = ('content_hash', 'is_blocked')
COMMENT_COLUMNS = ('id', 'issue_id', 'author', 'text', 'created_at')
DEPENDENCY_COLUMNS = ('id', 'issue_id', 'type', 'created_at', 'created_by', 'metadata', 'thread_id',
                      'depends_on_issue_id', 'depends_on_wisp_id', 'depends_on_external')
LABEL_COLUMNS = ('issue_id', 'label')
#: Integer columns `bd export` leaves out when they are 0 (measured against `bd export --all` at the real shape).
#: priority is NOT here: bd export writes priority 0.
ZERO_OMITTED = frozenset(('compaction_level', 'ephemeral', 'is_template', 'no_history', 'pinned', 'timeout_ns'))
DATETIME_COLUMNS = frozenset(('created_at', 'updated_at', 'closed_at', 'compacted_at', 'last_activity', 'due_at',
                              'defer_until', 'started_at'))


def _name(value):
    if not isinstance(value, str) or not DATABASE_NAME.fullmatch(value):
        raise ValueError('Not a valid project database name')
    return value


def _ids(values):
    """The kept closed ids, an ARRAY of valid issue ids (r7, codexrev 3): a missing, null, false or '' value is not
    an empty selection."""
    if not isinstance(values, list):
        raise ValueError('The kept ids are not an array')
    out = []
    for value in values:
        if not isinstance(value, str) or not ISSUE_ID.fullmatch(value):
            raise ValueError('Not a valid issue id in the index')
        out.append(value)
    return out


def _second(value):
    if not isinstance(value, str) or not SECOND.fullmatch(value):
        raise ValueError('Not a valid index time')
    return value


#: The JSON-typed columns read (bd 1.2.2: issues.metadata, dependencies.metadata). They are what others wrote and can
#: nest, so they are read as TEXT: the answer's own nesting is then the query's (fixed and shallow) and each of these
#: texts is parsed alone with the guard (``_json_text``).
JSON_TEXT_COLUMNS = frozenset({'metadata'})


def _json_object(columns, alias=''):
    prefix = alias + '.' if alias else ''
    return 'JSON_OBJECT(%s)' % ', '.join(
        ("'%s', CAST(%s`%s` AS CHAR)" if c in JSON_TEXT_COLUMNS else "'%s', %s`%s`") % (c, prefix, c) for c in columns)


def _json_text(value):
    """A JSON-typed column's text, parsed with the guard (bounded nesting; a ValueError fails the batch and the work
    path reads). A value that is not text is as dolt gave it."""
    if isinstance(value, str):
        import record_json
        return record_json.loads(value)
    return value


def _project_queries(pid, db, entry):
    """The tagged queries for one project. ``entry`` is its index ({'t', 'closed_open'}); without one, the project is
    not read here (it takes the work path, which rebuilds the index)."""
    pid, db = _name(pid), _name(db)
    t = _second(entry.get('t'))
    kept = _ids(entry.get('closed_open'))
    kept_sql = ', '.join("'%s'" % i for i in kept) or "''"
    d = '`%s`' % db
    # R1: a closed row is read (and so re-judged) when it moved, or a comment came, or an event about it came, at or
    # after T; or when the index says it is kept. One UNION of index-friendly branches, joined to the issues once
    # (the nested IN (... OR ...) form cost 0.30 s on the 9,732-row real-shape project; this form 0.06 s, same ids).
    # A branch may name an open row (already in) or an id with no issue (the join to the issues drops it).
    tasks = ("SELECT `id` FROM {d}.`issues` WHERE `status` <> 'closed' "
             "UNION SELECT `id` FROM {d}.`issues` WHERE `id` IN ({kept}) "
             "UNION SELECT `id` FROM {d}.`issues` WHERE `status` = 'closed' AND `updated_at` >= '{t}' "
             "UNION SELECT `issue_id` FROM {d}.`comments` WHERE `created_at` >= '{t}' "
             "UNION SELECT x.`depends_on_issue_id` FROM {d}.`dependencies` x JOIN {d}.`issues` e ON e.`id` = x.`issue_id` "
             "WHERE x.`type` = 'parent-child' AND e.`issue_type` = 'event' AND (e.`created_at` >= '{t}' OR e.`updated_at` >= '{t}')"
             ).format(d=d, t=t, kept=kept_sql)
    # The rows: the tasks, and the event rows whose parent is one of them. (dolt refuses a CTE that names an earlier
    # CTE, so the task set is a derived table, written twice.)
    rows = ("SELECT `id` FROM ({tasks}) a UNION SELECT e.`id` FROM {d}.`issues` e JOIN {d}.`dependencies` x "
            "ON x.`issue_id` = e.`id` WHERE e.`issue_type` = 'event' AND x.`type` = 'parent-child' "
            "AND x.`depends_on_issue_id` IN ({tasks})").format(d=d, tasks=tasks)
    q = []
    # ONE statement for the rows: each issue carries its labels, dependencies (with the other side's status),
    # comments and dependent count, by correlated subqueries on the issue_id indexes. The candidate set is
    # evaluated once per project, not once per kind.
    # kittrial-c3rh: the other side's status is a subselect of its own. As a LEFT JOIN inside this correlated subquery
    # dolt 2.2.0 reads `issues` again for every row, and a large project never ended within READ_TIMEOUT_SECONDS.
    dep = (_json_object(DEPENDENCY_COLUMNS, 'x')[:-1] +
           ", 'depends_on_status', (SELECT o.`status` FROM {d}.`issues` o WHERE o.`id` = x.`depends_on_issue_id`))"
           ).format(d=d)
    nested = (_json_object(ISSUE_COLUMNS, 'i')[:-1] +
              ", '_labels', (SELECT JSON_ARRAYAGG(l.`label`) FROM {d}.`labels` l WHERE l.`issue_id` = i.`id`)"
              ", '_deps', (SELECT JSON_ARRAYAGG({dep}) FROM {d}.`dependencies` x WHERE x.`issue_id` = i.`id`)"
              ", '_comments', (SELECT JSON_ARRAYAGG({com}) FROM {d}.`comments` c WHERE c.`issue_id` = i.`id`)"
              ", '_blocking_dependents', (SELECT COUNT(*) FROM {d}.`dependencies` z WHERE z.`depends_on_issue_id` = i.`id` "
              "AND z.`type` = 'blocks'))"
              ).format(d=d, dep=dep, com=_json_object(COMMENT_COLUMNS, 'c'))
    q.append("SELECT '{p}/rows' AS q, JSON_ARRAYAGG({o}) AS j FROM {d}.`issues` i JOIN ({rows}) r ON r.`id` = i.`id`;".format(
        p=pid, o=nested, d=d, rows=rows))
    # R2 and R3: the guards over the CLOSED rows' comments and labels (a count alone misses a delete plus an add).
    q.append(_guard_query(pid, db, _second(entry['until']) if 'until' in entry else None))
    return q


def _guard_query(pid, db, until=None):
    """R2/R3: COUNT and BIT_XOR(CRC32) of the CLOSED rows' comments and labels. Each comment counts by the issue it is
    on, its id AND its content (author, text, created_at): an in-place edit of an old comment (r7, codexrev 4) or a
    comment moved between two closed issues (r8, codexrev 3) changes the guard.

    With an index's ``until`` (kittrial-c3rh) the same scan gives the four values a second time ('was_cn', ...), without
    what came after it: a comment made after it, and a task closed AND updated after it. ``until`` is never before T,
    so ``_project_queries`` reads each of those again; everything else still changes the guard."""
    pid, d = _name(pid), '`%s`' % _name(db)
    sides = [('', '1', '1')]                # the prefix, and which comments and labels count
    if until is not None:
        u = "'%s'" % _second(until)
        stays = "NOT (COALESCE(i.`closed_at` > %s, 0) AND COALESCE(i.`updated_at` > %s, 0))" % (u, u)
        sides.append(('was_', "NOT COALESCE(c.`created_at` > %s, 0) AND %s" % (u, stays), stays))

    def scan(table, value, which, n, x):
        # The checksum is made once a row, in a derived table, and folded once for each side.
        folded = ', '.join("COUNT(IF(r.`{0}in`, 1, NULL)) AS `{0}{1}`, COALESCE(BIT_XOR(IF(r.`{0}in`, r.`v`, 0)), 0) AS `{0}{2}`"
                           .format(side[0], n, x) for side in sides)
        tests = ', '.join('(%s) AS `%sin`' % (side[which], side[0]) for side in sides)
        return ("(SELECT {f} FROM (SELECT CRC32(CONCAT({v})) AS `v`, {t} FROM {d}.`{table}` {a} JOIN {d}.`issues` i "
                "ON i.`id` = {a}.`issue_id` WHERE i.`status` = 'closed') r) {a}"
                ).format(f=folded, v=value, t=tests, d=d, table=table, a=table[0])
    comments = scan('comments', "c.`issue_id`, CHAR(0), c.`id`, CHAR(0), COALESCE(c.`author`, ''), CHAR(0), "
                                "COALESCE(c.`text`, ''), CHAR(0), COALESCE(c.`created_at`, '')", 1, 'cn', 'cx')
    labels = scan('labels', "l.`issue_id`, CHAR(0), l.`label`", 2, 'ln', 'lx')
    names = ', '.join("'{0}', {1}.`{0}`".format(side[0] + field, field[0]) for side in sides for field in GUARD_FIELDS)
    return "SELECT '%s/guard' AS q, JSON_ARRAYAGG(JSON_OBJECT(%s)) AS j FROM %s, %s;" % (pid, names, comments, labels)


#: The tables the export reads (r10, GLM MUST-1): an uncommitted change to any of them means the HEAD-keyed export cache
#: the work path answers from is older than the guard this batch reads. bd commits its tracker writes; its own `config`
#: table may stay uncommitted and is not exported.
EXPORTED_TABLES = ('issues', 'comments', 'labels', 'dependencies')


def _dirty_query(pid, db):
    """r10: how many of the exported tables have uncommitted changes in this database's working set."""
    pid, db = _name(pid), _name(db)
    return ("SELECT '{p}/dirty' AS q, JSON_ARRAYAGG(JSON_OBJECT('n', s.`n`)) AS j FROM "
            "(SELECT COUNT(*) AS `n` FROM `{d}`.`dolt_status` WHERE `table_name` IN ({t})) s;"
            ).format(p=pid, d=db, t=', '.join("'%s'" % table for table in EXPORTED_TABLES))


def working_set_clean(answer, pid):
    """r10 (GLM MUST-1): True only when the batch read this project's exported tables as fully committed. A missing or
    malformed answer is not clean: the work path's rows then must not rebuild the index."""
    rows = answer.get('%s/dirty' % pid) if isinstance(answer, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    n = rows[0].get('n')
    return isinstance(n, int) and not isinstance(n, bool) and n == 0


def build_guard_batch(projects):
    """The clock and each project's guard, read BEFORE a slow-path (work) read rebuilds the index: a change between
    this moment and that read is re-judged next time (>= T), or fails the guard."""
    lines = ['START TRANSACTION READ ONLY;',
             "SELECT '_/clock' AS q, JSON_ARRAYAGG(JSON_OBJECT('t', UTC_TIMESTAMP(6))) AS j FROM DUAL;"]
    lines.extend(_guard_query(pid, db) for pid, db in projects)
    lines.extend(_dirty_query(pid, db) for pid, db in projects)
    lines.append('COMMIT;')
    return '\n'.join(lines) + '\n'


def new_index(database, clock_utc, closed_open, guard_row, fingerprint, later=None):
    """An index entry: T from the database clock (V4), the kept closed rows, the guard as integers, the host
    fingerprints. Every value is validated as read_index would. ``later`` is given when the rows were NOT read together
    with the guard (the work path): the seconds from before the guard's batch to after that read."""
    entry = {'schema': INDEX_SCHEMA, 'database': _name(database), 't': index_time(clock_utc),
             'until': index_until(clock_utc, later or 0), 'one_read': later is None,
             'closed_open': sorted(set(_ids(closed_open))),
             'guard': {f: int(str(guard_row[f])) for f in GUARD_FIELDS},
             'operators': fingerprint['operators'], 'standards': fingerprint['standards']}
    if not isinstance(entry['operators'], str) or not isinstance(entry['standards'], str):
        raise ValueError('No fingerprint for the host inputs')
    return entry


def build_batch(projects, index, guard_only=(), cold=()):
    """The whole read for one agents request: ``projects`` is [(project id, database name)] of the caller's
    already-authorized projects (V1, b); ``index`` maps project id to its index entry. ``guard_only`` are the other
    candidates, whose index must be (re)built after the work path reads them: only their guard is read, in the same
    transaction, so a page starts ONE dolt process (r7, codexrev 9; PM a). ``cold`` are the projects with an ABSENT
    index: their rows are read in this same transaction too, so a clean first page can build their index without a
    work process (kittrial-5bb.596 r3 F2); a damaged index is not cold and takes the work path. One read-only
    transaction."""
    lines = ['START TRANSACTION READ ONLY;',
             "SELECT '_/clock' AS q, JSON_ARRAYAGG(JSON_OBJECT('t', UTC_TIMESTAMP(6))) AS j FROM DUAL;"]
    for pid, db in projects:
        entry = index.get(pid) if isinstance(index, dict) else None
        if entry is None:
            entry = {'t': '1970-01-01 00:00:00', 'closed_open': []}      # pure tests; the reader never sends this
        lines.extend(_project_queries(pid, db, entry))
    for pid, db in cold:
        lines.extend(_project_queries(pid, db, {'t': '1970-01-01 00:00:00', 'closed_open': []}))
    lines.extend(_guard_query(pid, db) for pid, db in guard_only)
    # r10 (GLM MUST-1): every project's working set, so a fallback is prepared for an index rebuild only when the
    # export cache it answers from can hold what this guard read.
    lines.extend(_dirty_query(pid, db) for pid, db in list(projects) + list(cold) + list(guard_only))
    lines.append('COMMIT;')
    return '\n'.join(lines) + '\n'


def parse_answer(text):
    """{tag: rows} from dolt's json output: one object per answered statement, each tagged query exactly one row."""
    found = {}
    decoder = json.JSONDecoder()
    i = 0
    text = text if isinstance(text, str) else ''
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        obj, i = decoder.raw_decode(text, i)        # ValueError on anything that is not json
        rows = obj.get('rows') if isinstance(obj, dict) else None
        if not obj:
            continue                                # START TRANSACTION (or an empty answer, never a tagged one)
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or 'q' not in rows[0]:
            raise ValueError('An answer that is not one tagged row')
        tag, value = rows[0]['q'], rows[0].get('j')
        if isinstance(value, str):
            # Server mode prints a JSON column as JSON text. Its nesting is the query's own (fixed and shallow): every
            # value in it is a scalar or a string, the JSON-typed columns included (read as text, JSON_TEXT_COLUMNS),
            # so the fast parser reads it; ValueError if it is not JSON.
            value = json.loads(value)
        if tag in found:
            raise ValueError('A tag answered twice')
        if not isinstance(value, list):
            raise ValueError('An answer that is not an array')      # never read as empty (PM e)
        found[tag] = value
    return found


#: A database time bd export can write: from the year 1000 on, whole seconds (a fraction of zeros only).
WHEN = re.compile(r'[1-9]\d{3}' + SECOND.pattern[5:] + r'(?:\.0+)?', re.ASCII)


def _when(value):
    """'YYYY-MM-DD HH:MM:SS[.000000]' -> 'YYYY-MM-DDTHH:MM:SSZ', as bd export writes it; None stays None.

    bd export fails on a year below 1000, and a fraction that is not zero would be lost: either is a ValueError."""
    if value is None:
        return value
    if not isinstance(value, str) or not WHEN.fullmatch(value):
        raise ValueError('Not a time bd export writes')
    return value[:10] + 'T' + value[11:19] + 'Z'


def _clean(record, columns, datetimes=DATETIME_COLUMNS):
    out = {}
    for column in columns:
        value = record.get(column)
        if value is None or value == '' or (column in ZERO_OMITTED and value in (0, '0')):
            continue
        out[column] = _when(value) if column in datetimes else value
    return out


#: Every key must be present. Empty array aggregates may be null. COUNT always returns an integer.
PROJECTED_AGGREGATES = ('_labels', '_deps', '_comments', '_blocking_dependents')
#: The fields every issue row must carry, and their types (r8, codexrev 4): a row with only an id was read as a task.
REQUIRED_ROW_FIELDS = (('title', str), ('status', str), ('priority', int), ('issue_type', str),
                       ('created_at', str), ('updated_at', str))


def _check_row(issue):
    """The whole of one returned row, before it can make a page complete or replace an index (r7/r8, codexrev 3-4):
    a usable id, the required fields with their types, and each aggregate an array (or null, as an empty aggregate
    may come back) of the right kind."""
    if not isinstance(issue, dict) or not isinstance(issue.get('id'), str) or not ISSUE_ID.fullmatch(issue['id']):
        raise ValueError('A row without a usable issue id')
    for field, kind in REQUIRED_ROW_FIELDS:
        value = issue.get(field)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise ValueError('A row without its %s' % field)
    # r9 (codexrev 1): the query projects every aggregate, so each key must be PRESENT; an absent key is not an explicit
    # SQL null (which, like [], is legitimate for an empty array aggregate).
    for field in PROJECTED_AGGREGATES:
        if field not in issue:
            raise ValueError('A row without its %s' % field)
    for field, element in (('_labels', str), ('_deps', dict), ('_comments', dict)):
        value = issue[field]
        if value is None:
            continue
        if not isinstance(value, list) or any(not isinstance(item, element) for item in value):
            raise ValueError('A malformed %s aggregate' % field)
    for comment in issue['_comments'] or ():
        # r9 (codexrev 1): each comment carries its members; an empty object is not a comment.
        if any(not isinstance(comment.get(member), str) for member in ('id', 'issue_id', 'text', 'created_at')) or \
                'author' not in comment or not isinstance(comment['author'], (str, type(None))):
            raise ValueError('A comment without its members')
    dependents = issue['_blocking_dependents']
    if type(dependents) is not int or dependents < 0:
        raise ValueError('A malformed dependent count')


def batch_clock(answer):
    """The batch's own clock, a database UTC time (r8, codexrev 4): a missing or malformed clock fails the read."""
    rows = answer.get('_/clock') if isinstance(answer, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError('No batch clock')
    value = rows[0].get('t')
    if not isinstance(value, str) or not CLOCK.fullmatch(value):
        raise ValueError('A malformed batch clock')
    import datetime
    datetime.datetime.strptime(value[:19], '%Y-%m-%d %H:%M:%S')   # r9 (codexrev 2): a real calendar date, or ValueError
    return value


def _export_issue(issue):
    row = _clean(issue, ISSUE_COLUMNS)
    # bd writes these even when the value is the empty string.
    for key in ('title', 'external_ref', 'compacted_at_commit'):
        if issue.get(key) is not None:
            row[key] = issue[key]
    for key in ('closed_by_session', 'source_repo', 'hook_bead', 'role_bead', 'agent_state',
                'last_activity', 'role_type', 'rig'):
        row.pop(key, None)
    if not row.get('original_size'):
        row.pop('original_size', None)
    for key in ('ephemeral', 'pinned', 'is_template', 'no_history'):
        if key in row:
            if row[key] != 1:
                raise ValueError('Unsupported boolean value')
            row[key] = True
    if 'compaction_level' in issue and issue['compaction_level'] is None:
        raise ValueError('Cannot export a NULL compaction level')
    if 'timeout_ns' in row:
        row['timeout'] = row.pop('timeout_ns')
    if 'metadata' in row:
        row['metadata'] = _export_metadata(_json_text(row['metadata']))
        if row['metadata'] == {}:
            del row['metadata']
    if 'waiters' in row:
        try:
            waiters = _json_text(row.pop('waiters'))
        except json.JSONDecodeError:
            waiters = None
        if isinstance(waiters, list) and waiters:
            if not all(isinstance(name, str) for name in waiters):
                raise ValueError('Unsupported waiters')
            row['waiters'] = waiters
    return row


def _export_metadata(value):
    """Issue metadata is a value. Leave large whole numbers to the native export."""
    if isinstance(value, list):
        return [_export_metadata(x) for x in value]
    if isinstance(value, dict):
        return {key: _export_metadata(value[key]) for key in sorted(value)}
    if type(value) in (int, float) and abs(value) > 2**53:
        raise ValueError('Unsupported issue metadata integer')
    return value


def _check_dependency_metadata(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError('Unsupported dependency metadata key')
            _check_dependency_metadata(key)
            _check_dependency_metadata(item)
    elif isinstance(value, list):
        for item in value:
            _check_dependency_metadata(item)
    elif isinstance(value, str):
        if not value.isascii() or not value.isprintable():
            raise ValueError('Unsupported dependency metadata text')
    elif value is not None and not isinstance(value, bool):
        raise ValueError('Unsupported dependency metadata value')


def _dependency_json(value):
    """History hashes this exact text. Refuse numbers and non-printable or non-ASCII text."""
    _check_dependency_metadata(value)
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _export_dependency(edge):
    targets = [edge[key] for key in ('depends_on_issue_id', 'depends_on_wisp_id', 'depends_on_external')
               if edge.get(key) is not None]
    if len(targets) != 1:
        raise ValueError('Ambiguous dependency')
    dep = dict(issue_id=edge.get('issue_id'), depends_on_id=targets[0],
               type=edge.get('type'), created_at=_when(edge.get('created_at')))
    for key in ('created_by', 'thread_id'):
        if edge.get(key):
            dep[key] = edge[key]
    if edge.get('depends_on_status') is not None:
        dep['depends_on_status'] = edge['depends_on_status']
    raw = edge.get('metadata')
    if raw is not None:
        dep['metadata'] = _dependency_json(_json_text(raw))
    return dep


def export_rows(answer, pid):
    """Assemble bd export rows. The Agents query additionally supplies the target status."""
    rows = answer.get('%s/rows' % pid) if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        raise ValueError('The answer has no rows for this project')
    out = []
    for issue in rows:
        _check_row(issue)
        row = dict(_export_issue(issue), _type='issue')
        if issue['_labels']:
            row['labels'] = sorted(issue['_labels'])
        deps = [_export_dependency(edge) for edge in issue['_deps'] or ()]
        if deps:
            row['dependencies'] = deps
        comments = [dict(c, created_at=_when(c['created_at'])) for c in issue['_comments'] or ()]
        if comments:
            row['comments'] = sorted(comments, key=lambda c: (c['created_at'], c['id']))
        row['dependency_count'] = sum(edge['type'] == 'blocks' for edge in deps)
        row['dependent_count'] = issue['_blocking_dependents']
        row['comment_count'] = len(comments)
        out.append(row)
    return out


def index_time(database_utc):
    """T for the index (V4): the database's UTC_TIMESTAMP, floored to the second, less one second (a comment's
    created_at is stored to the second, rounded)."""
    if not isinstance(database_utc, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?', database_utc):
        raise ValueError('Not a database UTC time')
    from datetime import datetime, timedelta
    moment = datetime.strptime(database_utc[:19], '%Y-%m-%d %H:%M:%S') - timedelta(seconds=1)
    return moment.strftime('%Y-%m-%d %H:%M:%S')


def index_until(database_utc, later=0):
    """The moment up to which an index's rows were judged (kittrial-c3rh), on the DATABASE's clock: its UTC_TIMESTAMP and
    the seconds ``later``, both rounded up (a created_at is stored to the second, rounded). The service's own date is
    never used, so it may differ."""
    import math
    from datetime import datetime, timedelta
    moment = datetime.strptime(index_time(database_utc), '%Y-%m-%d %H:%M:%S') + timedelta(seconds=2 + math.ceil(later))
    return moment.strftime('%Y-%m-%d %H:%M:%S')


# -- running the batch (V3, PM a and f) ------------------------------------------------------------------------------
class DirectReadFailed(Exception):
    """One fixed sentence: the reason stays out of the message, because dolt's own text can name a DSN or worse."""

    def __init__(self):
        super().__init__('The direct read failed')


#: The longest a direct read may take before the project falls back to the work path.
READ_TIMEOUT_SECONDS = 20


def _named_database(root, pid):
    """The database a project's OWN .beads/metadata.json names, valid by DATABASE_NAME, or None. A symlinked project
    directory or .beads names nothing (r6, Neon MUST-1: projects/alpha/.beads -> projects/secret/.beads named
    secret's database for alpha)."""
    import admin
    from pathlib import Path
    root = Path(root)
    try:
        path = admin.project_dir(root, pid)             # validates the name; refuses a symlinked project directory
    except (ValueError, OSError):
        return None
    beads = path / '.beads'
    if beads.is_symlink() or not beads.is_dir():
        return None
    document = admin.project_metadata_document(root, pid)   # metadata.json itself is opened O_NOFOLLOW
    name = document.get('dolt_database') if isinstance(document, dict) else None
    return name if isinstance(name, str) and DATABASE_NAME.fullmatch(name) else None


def project_database(root, pid):
    """V2 and r6: the database the direct read may query for ``pid``, or ValueError. It is the one its own real .beads
    names; the project is a server project (admin.server_metadata_fault None) on the deployment's own port (Neon
    SHOULD-1), since the direct read connects to that server."""
    import admin
    from pathlib import Path
    name = _named_database(root, pid)
    if name is None:
        raise ValueError('No valid project database')
    document = admin.project_metadata_document(Path(root), pid)
    if admin.server_metadata_fault(document) is not None:
        raise ValueError('Not a server project')
    port = str(admin.config(Path(root)).get('port') or '')
    if not port.isdigit() or str(document.get('dolt_server_port')) != port:
        raise ValueError('Not on the deployment\'s server')
    if document.get('dolt_server_host') != LOCAL_SERVER_HOST:
        raise ValueError('Not on the deployment\'s server')
    return name


def database_owners(root):
    """{database: [project ids]} over EVERY project directory (symlinked ones ignored), not over a caller's projects
    (r6, Neon MUST-3): a database two projects name is refused for every caller. Any project whose own .beads names
    a database counts, even one the direct read would not query for other reasons."""
    from pathlib import Path
    projects = Path(root) / 'projects'
    owners = {}
    if projects.is_symlink() or not projects.is_dir():
        return owners
    for entry in sorted(projects.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        name = _named_database(root, entry.name)
        if name is not None:
            owners.setdefault(name, []).append(entry.name)
    return owners


def direct_candidates(root, project_ids):
    """{pid: (path, database, fingerprint)} for those of ``project_ids`` (the caller's authorized projects, fixed
    before any read) the direct read may query: a valid database of their own on the deployment's server, named by
    no other project. A project left out takes the work path."""
    import admin
    from pathlib import Path
    root = Path(root)
    owners = database_owners(root)
    found = {}
    for pid in project_ids:
        try:
            path = admin.project_dir(root, pid)
            database = project_database(root, pid)
        except (ValueError, OSError):
            continue
        if owners.get(database) != [pid]:
            continue
        found[pid] = (path, database, context_fingerprint(root, path))
    return found


def enabled(root):
    """Whether the deployment allows the direct read: false only when deployment.private.json says
    ``"agents_page_direct_read": false``, the supported fallback for an unsupported bd or dolt (see the module
    docstring). A deployment file that cannot be read leaves the default, on: the read then fails closed elsewhere."""
    import admin
    from pathlib import Path
    try:
        return admin.config(Path(root)).get('agents_page_direct_read') is not False
    except Exception:                       # noqa: BLE001 - no deployment file (a test root): the default
        return True


def dolt_argv(root):
    """The dolt client's argv, as admin.sql builds it but with json results. The password is NOT here (V3)."""
    import admin
    port = str(admin.config(root).get('port') or '')
    if not port.isdigit():
        raise ValueError('The deployment port is not a number')
    return [str(root / 'bin' / 'dolt'), '--host', LOCAL_SERVER_HOST, '--port', port, '--no-tls', '--user', 'root',
            'sql', '--result-format', 'json']


def run_batch(root, sql, timeout=READ_TIMEOUT_SECONDS):
    """Run ``sql`` (on stdin) with the kit's own credentials (admin.environment: DOLT_CLI_PASSWORD) and parse the
    tagged answers. Any failure raises DirectReadFailed and nothing of dolt's output or the cause travels with it."""
    import subprocess
    from pathlib import Path
    root = Path(root)
    failed = False
    answer = None
    try:
        import admin
        environment = admin.environment(root)
        # r7 (codexrev 7): the password reaches the client ONLY as DOLT_CLI_PASSWORD (admin.environment also sets
        # BEADS_DOLT_PASSWORD for bd); any other variable that holds it is dropped.
        secret = environment.get('DOLT_CLI_PASSWORD')
        if secret:
            environment = {key: value for key, value in environment.items()
                           if key == 'DOLT_CLI_PASSWORD' or value != secret}
        done = subprocess.run(dolt_argv(root), input=sql, env=environment, cwd=str(root),
                              capture_output=True, text=True, timeout=timeout)
        if done.returncode != 0:
            failed = True
        else:
            answer = parse_answer(done.stdout)
    except Exception:                       # noqa: BLE001 - every cause becomes the same fixed refusal
        failed = True
    if failed or answer is None:
        raise DirectReadFailed() from None
    return answer


# -- the closed_open_items index (design A', ruling R1-R5) -----------------------------------------------------------
INDEX_NAME = '.agent-page-index.json'
INDEX_SCHEMA = 4   # kittrial-c3rh: `until` and `one_read`; an older index (schema 3) reads as none
GUARD_FIELDS = ('cn', 'cx', 'ln', 'lx')
#: The .standards walk stops here: a register this large is read the slow way.
STANDARDS_MAX_ENTRIES = 20000


def _sha(value):
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def context_fingerprint(root, project):
    """The host inputs that can change a CLOSED row's judgement outside the tracker (R3): the deployment's operator
    list (admin.operators, what the endpoint gives every read) and the project's .standards register (names, sizes and
    modification times, without following links). None for a value that cannot be read: such an index is unusable."""
    import admin
    from pathlib import Path
    out = {}
    try:
        out['operators'] = _sha(sorted(str(x) for x in admin.operators(Path(root))))
    except Exception:                       # noqa: BLE001 - unreadable config: no fingerprint, no direct read
        out['operators'] = None
    entries = []
    base = Path(project) / '.standards'
    try:
        if base.is_symlink():
            raise ValueError('a linked register is not fingerprinted')
        if base.is_dir():
            for top, dirs, files in os.walk(base, followlinks=False):
                for name in sorted(dirs + files):
                    full = Path(top) / name
                    st = os.lstat(full)
                    entries.append([str(full.relative_to(base)), st.st_size, st.st_mtime_ns, st.st_mode])
                    if len(entries) > STANDARDS_MAX_ENTRIES:
                        raise ValueError('register too large')
        out['standards'] = _sha(sorted(entries))
    except Exception:                       # noqa: BLE001
        out['standards'] = None
    return out


def read_index(project):
    """The project's index, or None when it is missing, unreadable, of another schema, or holds a value that would
    not pass the batch's own validation."""
    from pathlib import Path
    path = Path(project) / INDEX_NAME
    try:
        if path.is_symlink() or not path.is_file():
            return None
        entry = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(entry, dict) or entry.get('schema') != INDEX_SCHEMA:
            return None
        _name(entry.get('database'))
        if _second(entry.get('until')) < _second(entry.get('t')) or type(entry.get('one_read')) is not bool:
            return None
        _ids(entry.get('closed_open'))
        guard = entry.get('guard')
        if not isinstance(guard, dict) or any(type(guard.get(f)) is not int for f in GUARD_FIELDS):
            return None
        if not isinstance(entry.get('operators'), str) or not isinstance(entry.get('standards'), str):
            return None
        return entry
    except (OSError, ValueError, TypeError, UnicodeError):
        return None


#: How old T may grow before a direct read rolls the index forward. An older T stays correct (R1 re-judges every
#: closed row changed since T; the guard must still match); it only widens the re-judged set. Each rewrite is an
#: fsync'd rename (about 0.1 s), so a read that changed nothing does not rewrite.
ROLL_SECONDS = 300


def index_needs_write(entry, kept, clock_utc):
    """Whether a direct read must rewrite ``entry``: its kept closed rows changed, or T is ROLL_SECONDS old, or its rows
    were not read together with its guard (kittrial-c3rh: the work path may have judged a comment dated past ``until``
    that the guard never held; once removed, nothing would tell)."""
    import datetime
    if entry.get('one_read') is False:
        return True
    if sorted(set(kept)) != list(entry.get('closed_open') or []):
        return True
    try:
        then = datetime.datetime.strptime(entry['t'], '%Y-%m-%d %H:%M:%S')
        now = datetime.datetime.strptime(index_time(clock_utc), '%Y-%m-%d %H:%M:%S')
    except (KeyError, TypeError, ValueError):
        return True
    return (now - then).total_seconds() >= ROLL_SECONDS


def write_index(project, entry):
    """Write the index in one rename (coordination.atomic: a unique, private temporary file per writer)."""
    from pathlib import Path
    import coordination
    coordination.atomic(Path(project) / INDEX_NAME, entry)


def index_absent(project):
    """True only when NO index file exists (kittrial-5bb.596 r3 F2). An existing but unreadable or invalid
    file is damaged, not absent, and keeps the .592 visible work-path fallback."""
    from pathlib import Path
    try:
        return not os.path.lexists(Path(project) / INDEX_NAME)
    except OSError:
        return False


def index_usable(entry, database, fingerprint):
    """Whether a direct read may trust ``entry``: the same database (V2) and the same host inputs (R3)."""
    return (isinstance(entry, dict) and entry.get('database') == database
            and fingerprint.get('operators') is not None and entry.get('operators') == fingerprint['operators']
            and fingerprint.get('standards') is not None and entry.get('standards') == fingerprint['standards'])


def guard_matches(entry, guard_rows, clean=True):
    """R2/R3: the batch's guard over the closed rows' comments and labels equals the index's: all of it, or what is left
    without what came after the index's ``until`` (kittrial-c3rh), which the batch read again. With uncommitted changes
    (not ``clean``) only all of it counts."""
    if not isinstance(guard_rows, list) or len(guard_rows) != 1 or not isinstance(guard_rows[0], dict):
        return False

    def same(side):
        try:
            return all(int(str(guard_rows[0].get(side + f))) == entry['guard'][f] for f in GUARD_FIELDS)
        except (TypeError, ValueError, KeyError):
            return False
    return same('') or (clean and same('was_'))
