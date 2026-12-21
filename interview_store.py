"""The interviews' own folder: ``projects/<name>/.interviews/<interview-id>/`` (kittrial-5bb.672, slice 1).

An interview is a line file like a room, under its own root with its own ids, record and line
schema. A project member asks ONE question at a time; a guest (a person an interview link let
in) answers, skips or pauses. The file layer is the rooms one (``rooms.py``) under that root
and schema: segments of JSON lines, an index that is only a cache of the lines, a torn last
line set aside as ``.incomplete``, and its own backup file. An older kit never opens the
folder, and the rooms readers never see it.

Nothing here takes a lock. The service holds the interview's own lock around every write (the
outer lock of the design's lock order), as a room's routes hold the project's room lock.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('interview_store.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import base64
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import unicodedata
from pathlib import Path

import record_json
from admin import read_regular_text
from http_auth import now_iso as epoch_iso
import rooms
from rooms import (ITEM_KINDS, OPERATION_ID, Refusal, _atomic_json, _atomic_write, _parse_lines, _plain_text,
                   _quarantine, _refuse_symlink, _timestamp, check_item_kind, check_title, now_iso)

FOLDER = '.interviews'
INDEX = 'index.json'
RECORD = 'interview.json'
#: The guest session's idle stamp, saved at most every few minutes (section 0 of the design).
GUEST = 'guest.json'
#: The interview's own item-decision lock: not data, never listed, never backed up.
LOCK = '.item-decisions.lock'
SEGMENT_SUFFIX = '.jsonl'
SCHEMA_VERSION = 1
MIB = 1024 * 1024
LIMIT_DEFAULTS = {
    'segment_messages': 5000,
    'segment_bytes': 4 * MIB,
}

INTERVIEW_ID = re.compile(r'iv-[0-9a-f]{12}\Z')
LINK_ID = re.compile(r'il-[0-9a-f]{12}\Z')
SEGMENT_NAME = re.compile(r'[0-9]{6,}\.jsonl\Z')
SEGMENT_ANY = re.compile(r'([0-9]{6,})\.jsonl\Z')
QUARANTINE_NAME = re.compile(r'[0-9]{6,}\.jsonl\.[a-f0-9]{16,64}\.incomplete\Z')
TEMP_NAME = re.compile(r'.+\.tmp\Z')

#: Who may author a line: a project member (the member roles, by a person's session), a guest
#: (an interview link's guest session) and the service itself (a line nobody sent).
MEMBER_ROLES = ('viewer', 'contributor', 'coordinator', 'owner', 'superuser')
ROLES = MEMBER_ROLES + ('guest', 'service')
AUTHOR_FIELDS = {'id', 'name', 'role'}
#: The line kinds. Slice 1: the member's question and the guest's answer, skip and pause. Slice 2
#: (kittrial-5bb.673 step 3a) adds the interviewer's ack, note and summary, posted by a member by
#: hand as the question is (design 2.2-2.5).
MEMBER_KINDS = ('question', 'ack', 'note', 'summary')
#: Step 3c adds the guest's correction of the end summary ("Fix something", design 2.5): a guest line
#: under its link, as an answer is.
GUEST_KINDS = ('answer', 'skip', 'pause', 'correction')
#: Step 3b: the items a confirmed summary becomes and their completion marker, both the service's
#: (design 2.5 step 6), and a member's decisions on them, which are a room item's lines (rooms.py)
#: with an interview's evidence pointer.
SERVICE_KINDS = ('item', 'items-complete')
DECISION_KINDS = ('item-event',) + rooms.INTENT_KINDS
ITEM_LINE_KINDS = SERVICE_KINDS + DECISION_KINDS
LINE_KINDS = MEMBER_KINDS + GUEST_KINDS + ITEM_LINE_KINDS
LINE_FIELDS = {'schema_version', 'sequence', 'operation_id', 'kind', 'author', 'created_at', 'text'}
#: A guest's line names the link it came in by.
GUEST_LINE_FIELDS = LINE_FIELDS | {'link_id'}
#: A note maps brief points to ``{status, note}`` and has no text (design 2.3).
NOTE_LINE_FIELDS = (LINE_FIELDS - {'text'}) | {'points'}
#: A summary carries its revision number, its draft items and their digest (design 2.5).
SUMMARY_LINE_FIELDS = LINE_FIELDS | {'revision', 'drafts', 'drafts_digest'}
#: A member's ack and summary name the guest session they were written in: the link that was live
#: (r3). A line written before r3 has no such field and belongs to no guest's session.
SESSION_FIELD = frozenset({'session_link'})
DRAFT_FIELDS = {'kind', 'title', 'text', 'point'}
#: An item names its interview, the summary it came from and its place among the drafts.
ITEM_LINE_FIELDS = {'schema_version', 'sequence', 'operation_id', 'kind', 'stable_id', 'item_kind',
                    'title', 'text', 'point', 'source_summary_sequence', 'evidence', 'provenance',
                    'author', 'created_at'}
#: The marker has no author: it is the service's statement that every item of the confirmed
#: summary is in the file, and items are served only once it is.
ITEMS_COMPLETE_FIELDS = {'schema_version', 'sequence', 'operation_id', 'kind', 'summary_sequence',
                         'drafts_digest', 'created_at'}
#: An accept intent always names what it becomes, its content and its nonce (rooms round 5 and 6).
ITEM_INTENT_FIELDS = rooms.ITEM_INTENT_FIELDS_RECORD | {'nonce'}
STABLE_ID = re.compile(r'(iv-[0-9a-f]{12})#([1-9][0-9]{0,11}):([0-9]{1,2})\Z')
SERVICE_AUTHOR = {'id': 'service', 'name': 'Orchestra service', 'role': 'service'}
PROVENANCE_MAX = 400
NOTE_STATUSES = ('open', 'covered', 'not applicable')
SHA256_HEX = re.compile(r'[0-9a-f]{64}\Z')
#: A stored line's own shape bound: today's settings are not a stored line's bounds (see
#: ``_validate_line``); the writers below hold the design's limits.
STORED_TEXT_MAX = 100000
QUESTION_MAX = 600
#: The interviewer's posts (design table "The interviewer's posts", [should (6)]).
ACK_MAX = 200
NOTE_LINE_MAX = 300
SUMMARY_MAX = 4000
SUMMARIES_MAX = 4
DRAFTS_MAX = 20
DRAFT_TEXT_MAX = 600
POINT_MAX = 200
ANSWER_MAX = 4000
CORRECTIONS_MAX = 3
INTRO_MAX = 600
BRIEF_MAX = 4000
LABEL_MAX = 60
POINTS_MAX = 20
#: A label is printed as "LABEL (guest, invited by INVITER)" and names the guest to the
#: inviter, so it is a plain name: never something that reads as a role or a system part.
LABEL_WORDS = ('agent', 'coordinator', 'owner', 'superuser', 'admin', 'operator', 'viewer',
               'contributor', 'member', 'guest', 'system', 'invitedby')
#: Client keys may not start with these: the service's own lines (slice 2's automatic pause)
#: use them, so no client key can occupy one.
RESERVED_KEY_PREFIXES = ('service-',)
RECORD_FIELDS = {'schema_version', 'id', 'project', 'created_at', 'created_by', 'inviter_name', 'label',
                 'intro', 'brief', 'points', 'state', 'binding_confirmed_by', 'binding_confirmed_at',
                 'binding_confirmed_how', 'reissued_from', 'last_sequence'}
BINDING_HOW = ('button', 'check code')
#: The idle stamp on both clocks, as every expiry is checked on both: ``last_activity_at`` is the
#: service's monotone clock (``Service._expiry_now``) and ``last_activity_raw`` the wall clock.
STAMP_FIELDS = {'schema_version', 'last_activity_raw', 'last_activity_at', 'saved_at'}


# -- checks ---------------------------------------------------------------------------------------
def check_interview_id(value):
    if not isinstance(value, str) or not INTERVIEW_ID.fullmatch(value):
        raise Refusal(404, 'not_found', 'Interview not found')
    return value


def check_link_id(value):
    if not isinstance(value, str) or not LINK_ID.fullmatch(value):
        raise Refusal(422, 'invalid', 'Invalid interview link id')
    return value


def fold(text):
    """A name folded for comparison: NFKC-normalized, case-folded, without spaces or punctuation."""
    return ''.join(ch for ch in unicodedata.normalize('NFKC', text).casefold() if ch.isalnum())


def _label_has_reserved_word(norm_cf, folded):
    """Match reserved role/system words as whole words (and adjacent pairs like 'invited by')."""
    reserved = set(LABEL_WORDS)
    ws_tokens = [tok for tok in (fold(part) for part in norm_cf.split()) if tok]
    candidates = set(ws_tokens)
    candidates.add(folded)
    candidates.update(part for part in re.split(r'[^0-9a-z]+', norm_cf) if part)
    for index in range(len(ws_tokens) - 1):
        candidates.add(ws_tokens[index] + ws_tokens[index + 1])
    expanded = set(candidates)
    for tok in candidates:
        stripped = re.sub(r'[0-9]+', '', tok)
        if stripped:
            expanded.add(stripped)
    return bool(expanded & reserved)


def check_label_form(value):
    """The form of a guest label, before the service compares it with the names it knows.

    One line of 1-60 characters, not starting with ``@`` (after NFKC), containing at least one
    letter or digit, by the kit's plain-text rule, and holding none of the role and system words
    as whole words.
    """
    if not isinstance(value, str):
        raise Refusal(422, 'invalid', 'A label must be text')
    if re.search(r'[\x00-\x1f\x7f]', value):
        raise Refusal(422, 'invalid', 'A label is one line')
    text = value.strip()
    if not text or len(text) > LABEL_MAX:
        raise Refusal(422, 'invalid', 'A label must be 1-%d characters' % LABEL_MAX)
    norm = unicodedata.normalize('NFKC', text)
    if text.startswith('@') or norm.startswith('@'):
        raise Refusal(422, 'invalid', 'A label must not start with @')
    _plain_text(text, 'A label')
    folded = fold(text)
    if not folded:
        raise Refusal(422, 'invalid', 'A label must contain at least one letter or digit')
    if _label_has_reserved_word(norm.casefold(), folded):
        raise Refusal(422, 'label_reserved',
                      'A label must not read like a role or a system part; use a plain first name or nickname.')
    return text


def check_text(value, limit, what):
    """A human-authored text: the kit's plain-text rule, a size bound and no machine prefix."""
    if not isinstance(value, str):
        raise Refusal(422, 'invalid', '%s must be text' % what)
    if not value.strip():
        raise Refusal(422, 'invalid', '%s must not be empty' % what)
    if len(value) > limit:
        raise Refusal(422, 'too_long', '%s is at most %d characters; this one is %d.'
                      % (what, limit, len(value)))
    _plain_text(value, what)
    from reserved_comments import reserved_match
    if reserved_match(value) is not None:
        raise Refusal(422, 'reserved_text',
                      '%s cannot start with a reserved machine-record prefix; '
                      'write ordinary discussion, not a Kind: record.' % what)
    return value


def check_operation_id(value):
    if not isinstance(value, str) or not OPERATION_ID.fullmatch(value):
        raise Refusal(422, 'invalid', 'Invalid operation id')
    return value


def check_client_operation_id(value):
    """A client-chosen operation id: valid, and outside the interview's own namespace."""
    value = check_operation_id(value)
    if value.startswith(RESERVED_KEY_PREFIXES):
        raise Refusal(422, 'invalid', 'An Idempotency-Key may not start with %s: those names '
                                     'belong to the interview itself.' % ' or '.join(RESERVED_KEY_PREFIXES))
    return value


def _check_author_text(value):
    if not isinstance(value, dict) or set(value) != AUTHOR_FIELDS:
        raise Refusal(422, 'invalid', 'Invalid author')
    for field in ('id', 'name'):
        if not isinstance(value[field], str) or not value[field].strip() or len(value[field]) > 200:
            raise Refusal(422, 'invalid', 'Invalid author')
    _plain_text(value['name'], 'An author name')


def _check_member_author(value):
    _check_author_text(value)
    if value['role'] not in MEMBER_ROLES:
        raise Refusal(422, 'invalid', 'Only a project member asks a question; a guest answers.')
    return {'id': value['id'], 'name': value['name'], 'role': value['role']}


def _guest_author(link_id, name):
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        raise Refusal(422, 'invalid', 'Invalid guest name')
    _plain_text(name, 'A guest name')
    return {'id': 'guest:' + link_id, 'name': name, 'role': 'guest'}


def check_guest_stamps(value):
    """The shape of the saved idle stamp: when the guest was last active, on both clocks."""
    if not isinstance(value, dict) or set(value) != STAMP_FIELDS:
        raise ValueError('Invalid guest stamps')
    if value['schema_version'] != SCHEMA_VERSION or type(value['schema_version']) is not int:
        raise ValueError('Invalid guest stamps')
    for field in ('last_activity_raw', 'last_activity_at'):
        moment = value[field]
        if type(moment) not in (int, float) or not math.isfinite(moment) or moment <= 0:
            raise ValueError('Invalid guest stamps')
    _timestamp(value['saved_at'], 'guest stamps time')
    return value


def _check_record(record, interview_id):
    if (not isinstance(record, dict) or set(record) != RECORD_FIELDS
            or type(record['schema_version']) is not int or record['schema_version'] != SCHEMA_VERSION
            or record['id'] != interview_id or record['state'] not in ('open', 'closed')):
        raise ValueError('The interview record is invalid.')
    bounds = {'project': 200, 'created_by': 200, 'inviter_name': 200, 'label': LABEL_MAX,
              'intro': INTRO_MAX, 'brief': BRIEF_MAX}
    for field, limit in bounds.items():
        value = record[field]
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError('The interview record is invalid.')
        if field != 'brief' and not value.strip():
            raise ValueError('The interview record is invalid.')
    _timestamp(record['created_at'], 'interview time')
    points = record['points']
    if not isinstance(points, list) or len(points) > POINTS_MAX or any(
            not isinstance(point, str) or len(point) > BRIEF_MAX for point in points):
        raise ValueError('The interview record is invalid.')
    if record['binding_confirmed_how'] is not None and record['binding_confirmed_how'] not in BINDING_HOW:
        raise ValueError('The interview record is invalid.')
    for field in ('binding_confirmed_by', 'reissued_from'):
        value = record[field]
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 200):
            raise ValueError('The interview record is invalid.')
    if record['binding_confirmed_at'] is not None:
        _timestamp(record['binding_confirmed_at'], 'interview binding time')
    if type(record['last_sequence']) is not int or record['last_sequence'] < 0:
        raise ValueError('The interview record is invalid.')
    return record


# -- validation of a stored line ------------------------------------------------------------------
def _validate_author(value, kind, link_id=None):
    if not isinstance(value, dict) or set(value) != AUTHOR_FIELDS:
        raise ValueError('Invalid interview line author')
    for field in ('id', 'name'):
        if not isinstance(value[field], str) or not value[field].strip() or len(value[field]) > 200:
            raise ValueError('Invalid interview line author')
    role = value['role']
    if kind in MEMBER_KINDS or kind in DECISION_KINDS:
        if role not in MEMBER_ROLES:
            raise ValueError('Invalid interview line author role')
    elif kind in GUEST_KINDS:
        if role != 'guest' or value['id'] != 'guest:' + link_id:
            raise ValueError('Invalid interview line author role')
    elif role != 'service':
        raise ValueError('Invalid interview line author role')
    return value


def _validate_line(line, expected=None, interview_id=None):
    """One stored line's shape. ``interview_id``, when given, is the interview whose folder holds the
    line: an item line's stable id and evidence must name it (r2, agy F5 note 4)."""
    if not isinstance(line, dict):
        raise ValueError('Invalid interview line')
    kind = line.get('kind')
    if kind == 'question':
        required = LINE_FIELDS
    elif kind == 'ack':
        required = LINE_FIELDS | SESSION_FIELD.intersection(line)
    elif kind == 'note':
        required = NOTE_LINE_FIELDS
    elif kind == 'summary':
        required = SUMMARY_LINE_FIELDS | SESSION_FIELD.intersection(line)
    elif kind in GUEST_KINDS:
        required = GUEST_LINE_FIELDS
    elif kind == 'item':
        required = ITEM_LINE_FIELDS
    elif kind == 'items-complete':
        required = ITEMS_COMPLETE_FIELDS
    elif kind == 'item-event':
        required = rooms.ITEM_EVENT_FIELDS
        if line.get('event') == 'amend':
            required = rooms.ITEM_EVENT_FIELDS_AMEND_PARENT if 'parent' in line else rooms.ITEM_EVENT_FIELDS_AMEND
    elif kind == 'item-intent':
        required = ITEM_INTENT_FIELDS | ({'parent'} if 'parent' in line else set())
    elif kind == 'item-intent-attempt':
        required = rooms.ITEM_INTENT_ATTEMPT_FIELDS
    elif kind == 'item-intent-cancel':
        required = rooms.ITEM_INTENT_CANCEL_FIELDS
    else:
        raise ValueError('Invalid interview line kind')
    if set(line) != required:
        raise ValueError('Invalid interview line')
    if type(line['schema_version']) is not int or line['schema_version'] != SCHEMA_VERSION:
        raise ValueError('Invalid interview line schema')
    if type(line['sequence']) is not int or line['sequence'] < 1:
        raise ValueError('Invalid interview line sequence')
    if expected is not None and line['sequence'] != expected:
        raise ValueError('Invalid interview line sequence')
    if not isinstance(line['operation_id'], str) or not OPERATION_ID.fullmatch(line['operation_id']):
        raise ValueError('Invalid interview line operation id')
    _timestamp(line['created_at'], 'interview line time')
    if 'session_link' in line and not (isinstance(line['session_link'], str)
                                       and LINK_ID.fullmatch(line['session_link'])):
        raise ValueError('Invalid interview line session')
    if kind == 'items-complete':
        if type(line['summary_sequence']) is not int or line['summary_sequence'] < 1:
            raise ValueError('Invalid interview completion marker')
        if not isinstance(line['drafts_digest'], str) or not SHA256_HEX.fullmatch(line['drafts_digest']):
            raise ValueError('Invalid interview completion marker')
        return line
    link_id = None
    if kind in GUEST_KINDS:
        link_id = line['link_id']
        if not isinstance(link_id, str) or not LINK_ID.fullmatch(link_id):
            raise ValueError('Invalid interview line link id')
    _validate_author(line['author'], kind, link_id)
    if kind == 'note':
        _validate_note_points(line['points'])
        return line
    if kind in ITEM_LINE_KINDS:
        _validate_item_line(line, interview_id)
        return line
    text = line['text']
    # Today's settings are not a stored line's bounds: only its shape is checked here.
    if not isinstance(text, str) or len(text) > STORED_TEXT_MAX:
        raise ValueError('Invalid interview line text')
    if kind == 'summary':
        _validate_summary(line)
    if kind in ('skip', 'pause'):
        if text != '':
            raise ValueError('Invalid interview line text')
    elif not text.strip():
        raise ValueError('Invalid interview line text')
    return line


def _stored_string(value, *, empty=False):
    return isinstance(value, str) and len(value) <= STORED_TEXT_MAX and (empty or bool(value.strip()))


def _validate_note_points(points):
    if not isinstance(points, dict) or not points or len(points) > POINTS_MAX:
        raise ValueError('Invalid interview note points')
    for point, entry in points.items():
        if not _stored_string(point) or len(point) > BRIEF_MAX:
            raise ValueError('Invalid interview note point')
        if (not isinstance(entry, dict) or set(entry) != {'status', 'note'}
                or entry['status'] not in NOTE_STATUSES or not _stored_string(entry['note'], empty=True)):
            raise ValueError('Invalid interview note entry')


def _validate_summary(line):
    if type(line['revision']) is not int or line['revision'] < 1:
        raise ValueError('Invalid interview summary revision')
    drafts = line['drafts']
    if not isinstance(drafts, list) or len(drafts) > DRAFTS_MAX:
        raise ValueError('Invalid interview summary drafts')
    for draft in drafts:
        if (not isinstance(draft, dict) or set(draft) != DRAFT_FIELDS or draft['kind'] not in ITEM_KINDS
                or not all(_stored_string(draft[field]) for field in ('title', 'text', 'point'))):
            raise ValueError('Invalid interview summary draft')
    # The digest names the draft set a guest confirms (design 2.5 step 4): a stored summary whose
    # digest is not that of its own drafts is damaged, not a different confirmation.
    if not isinstance(line['drafts_digest'], str) or line['drafts_digest'] != drafts_digest(drafts):
        raise ValueError('Invalid interview summary digest')


def _validate_item_line(line, interview_id=None):
    """The kind's own fields of an item line or a decision line (step 3b): a room item's rules with
    an interview's evidence pointer, and the room's intent and cancel bounds. An item names the
    interview ``interview_id`` when it is given."""
    kind = line['kind']
    if kind == 'item':
        stable = STABLE_ID.fullmatch(line['stable_id']) if isinstance(line['stable_id'], str) else None
        evidence = (rooms.INTERVIEW_EVIDENCE.fullmatch(line['evidence'])
                    if isinstance(line['evidence'], str) else None)
        if (stable is None or evidence is None or line['item_kind'] not in ITEM_KINDS
                or type(line['source_summary_sequence']) is not int
                or str(line['source_summary_sequence']) != stable.group(2)
                or (evidence.group(1), evidence.group(2)) != (stable.group(1), stable.group(2))
                or (interview_id is not None and stable.group(1) != interview_id)):
            raise ValueError('Invalid interview item')
        if not all(_stored_string(line[field]) for field in ('title', 'text', 'point', 'provenance')):
            raise ValueError('Invalid interview item')
        return
    if type(line['target_sequence']) is not int or line['target_sequence'] < 1:
        raise ValueError('Invalid interview %s target' % kind)
    if kind == 'item-event':
        if line['event'] not in rooms.ITEM_EVENTS or line['state'] != rooms.ITEM_EVENTS[line['event']]:
            raise ValueError('Invalid interview item event')
        if not _stored_string(line['text'], empty=True):
            raise ValueError('Invalid interview item event text')
        if line['record'] is not None:
            if line['event'] != 'accept':
                raise ValueError('Invalid interview item event record')
            try:
                rooms.check_record(line['record'], rooms.INTERVIEW_EVIDENCE)
            except Refusal:
                raise ValueError('Invalid interview item event record') from None
        if line['event'] == 'amend' and not _stored_string(line['title']):
            raise ValueError('Invalid interview item event title')
        if 'parent' in line and (not isinstance(line['parent'], str) or not OPERATION_ID.fullmatch(line['parent'])):
            raise ValueError('Invalid interview item event parent')
        return
    if not isinstance(line['identity'], str) or not OPERATION_ID.fullmatch(line['identity']):
        raise ValueError('Invalid interview %s identity' % kind)
    if kind == 'item-intent':
        if (line['action'] != 'accept' or line['record_kind'] not in rooms.RECORD_KINDS
                or not isinstance(line['content'], str) or not rooms.CONTENT_DIGEST.fullmatch(line['content'])
                or not isinstance(line['nonce'], str) or not rooms.NONCE.fullmatch(line['nonce'])):
            raise ValueError('Invalid interview item intent')
        if 'parent' in line and (not isinstance(line['parent'], str) or not OPERATION_ID.fullmatch(line['parent'])):
            raise ValueError('Invalid interview item intent parent')
    elif kind == 'item-intent-cancel':
        if not isinstance(line['reason'], str) or not line['reason'].strip() or len(line['reason']) > 500:
            raise ValueError('Invalid interview item intent cancel')
        if (not isinstance(line['records'], list) or len(line['records']) > rooms.MAX_ATTEMPT_AUTHORS * 2
                or any(not isinstance(value, str) or not value.strip() or len(value) > 200
                       for value in line['records'])
                or type(line['record_may_exist']) is not bool):
            raise ValueError('Invalid interview item intent cancel')


def drafts_digest(drafts):
    """The SHA-256 of a summary's draft list in its canonical JSON form (design 1.2, 2.5)."""
    canonical = json.dumps(drafts, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


# -- paths ----------------------------------------------------------------------------------------
def interviews_root(project):
    path = Path(project) / FOLDER
    if path.is_symlink():
        raise Refusal(500, 'damaged', 'The project interviews folder is a symlink; refusing to use it.')
    if path.exists() and not path.is_dir():
        raise Refusal(500, 'damaged', 'The project interviews path is not a folder.')
    return path


def interview_dir(project, interview_id):
    check_interview_id(interview_id)
    path = interviews_root(project) / interview_id
    if path.is_symlink():
        raise Refusal(500, 'damaged', 'An interview folder is a symlink; refusing to use it.')
    if path.exists() and not path.is_dir():
        raise Refusal(500, 'damaged', 'An interview path is not a folder.')
    return path


def new_interview_id(project):
    """A fresh interview id that no folder of the project holds."""
    root = interviews_root(project)
    while True:
        value = 'iv-' + secrets.token_hex(6)
        if not (root / value).exists():
            return value


# -- segments -------------------------------------------------------------------------------------
def _parse(raw):
    """``rooms._parse_lines`` with this folder's wording: the torn-tail rule stays one."""
    try:
        return _parse_lines(raw)
    except ValueError as error:
        raise ValueError(str(error).replace('room segment', 'interview segment')) from None


def _set_aside(path, tail):
    """``rooms._quarantine`` with this folder's wording."""
    try:
        _quarantine(path, tail)
    except Refusal as error:
        raise Refusal(500, 'damaged', str(error).replace('Room recovery', 'Interview recovery')) from None


def _read_segment(path, first_sequence, interview_id=None):
    """Validated lines of one segment of ``interview_id``, quarantining a torn last line."""
    _refuse_symlink(path)
    try:
        raw = read_regular_text(path, raw=True)
        lines, tail = _parse(raw)
        parsed = []
        expected = first_sequence
        for line in lines:
            _validate_line(line, expected, interview_id)
            parsed.append(line)
            expected += 1
        if tail:
            # A complete JSON line without its newline is accepted after adding the newline;
            # anything else is a torn write and is set aside, as a room's is.
            try:
                line = record_json.loads(tail.decode('utf-8'))
                _validate_line(line, expected, interview_id)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                _set_aside(path, tail)
                _atomic_write(path, raw[:len(raw) - len(tail)])
                return parsed
            _atomic_write(path, raw + b'\n')
            parsed.append(line)
        return parsed
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        if isinstance(error, Refusal):
            raise
        raise Refusal(500, 'damaged', 'Interview %s is damaged: %s' % (path.name, error)) from None


def _segments(project, interview_id):
    folder = interview_dir(project, interview_id)
    if not folder.exists():
        raise Refusal(404, 'not_found', 'Interview not found')
    found = []
    for item in folder.iterdir():
        if item.name in (RECORD, GUEST, LOCK):
            continue
        if item.is_symlink():
            raise Refusal(500, 'damaged', 'An interview file is a symlink; refusing to use it.')
        match = SEGMENT_ANY.fullmatch(item.name)
        if match:
            found.append((int(match.group(1)), item))
            continue
        if QUARANTINE_NAME.fullmatch(item.name):
            continue
        if item.is_file() and TEMP_NAME.fullmatch(item.name):
            continue
        raise Refusal(500, 'damaged', 'Unknown file in interview %s: %s' % (interview_id, item.name))
    return sorted(found)


def load_lines(project, interview_id, start=1):
    """Stored lines of an interview from ``start`` on, validated and in sequence order.

    ``start=1`` is the whole interview. For a page, the index says which segment holds the
    sequence, so the read opens that segment and the ones after it, not every older one.
    """
    pairs = _segments(project, interview_id)
    first_index = 0
    expected = 1
    if start > 1:
        index = read_index(project)
        entry = index['interviews'].get(interview_id) or {}
        if entry.get('damaged'):
            raise Refusal(500, 'damaged', entry['damaged'])
        segments = entry.get('segments') or []
        chosen = next((item for item in segments if (item.get('last') or 0) >= start), None)
        if chosen is None:
            return []
        names = [path.name for _, path in pairs]
        if chosen['name'] not in names:
            return []
        first_index = names.index(chosen['name'])
        expected = chosen.get('first') or start
    lines = []
    for number, path in pairs[first_index:]:
        for line in _read_segment(path, expected, interview_id):
            _validate_line(line, expected, interview_id)
            lines.append(line)
            expected += 1
    return lines


# -- the index ------------------------------------------------------------------------------------
def _index_path(project):
    return interviews_root(project) / INDEX


def _interview_ids(project):
    root = interviews_root(project)
    if not root.exists():
        return []
    ids = []
    for item in root.iterdir():
        if item.is_symlink():
            raise Refusal(500, 'damaged', 'An interviews entry is a symlink; refusing to use it.')
        if item.name == INDEX:
            continue
        if item.is_file() and TEMP_NAME.fullmatch(item.name):
            continue
        if item.is_dir() and INTERVIEW_ID.fullmatch(item.name):
            # A create that died between mkdir and its record leaves an orphan folder. It is
            # not an interview; leave it alone rather than failing every other interview.
            if (item / RECORD).is_file():
                ids.append(item.name)
            continue
        raise Refusal(500, 'damaged', 'Unknown file in the interviews folder: %s' % item.name)
    return sorted(ids)


def rebuild_index(project, tolerant=False):
    """The index rebuilt from the segment files, which are the truth.

    A damaged interview must not take the whole project down: ``tolerant=True`` (what the read
    path uses) records the interview as damaged instead of raising. The default still raises a
    ``Refusal``, never a bare ``ValueError``/``KeyError``, for a caller that asked for a strict
    rebuild. A torn tail is handled (and set aside) when the interview is read; the index only
    records the complete lines, so a rebuild never invents a sequence.
    """
    interviews = {}
    for interview_id in _interview_ids(project):
        entry = {'last_sequence': 0, 'segments': []}
        try:
            expected = 1
            for number, path in _segments(project, interview_id):
                raw = read_regular_text(path, raw=True)
                parsed, _tail = _parse(raw)
                first = None
                for line in parsed:
                    _validate_line(line, expected, interview_id)
                    first = line['sequence'] if first is None else first
                    expected = line['sequence'] + 1
                if parsed:
                    entry['segments'].append({'name': path.name, 'bytes': len(raw),
                                              'count': len(parsed),
                                              'first': first,
                                              'last': parsed[-1]['sequence']})
                    entry['last_sequence'] = parsed[-1]['sequence']
        except Refusal:
            raise
        except (ValueError, KeyError, UnicodeDecodeError, OSError) as error:
            message = 'Interview %s is damaged: %s' % (interview_id, error)
            if not tolerant:
                raise Refusal(500, 'damaged', message) from None
            entry['damaged'] = message
        interviews[interview_id] = entry
    return {'schema_version': SCHEMA_VERSION, 'interviews': interviews}


def _cache_entry_ok(entry):
    """Whether one cached entry has the shape the readers index into (not whether it is true)."""
    if not isinstance(entry, dict) or type(entry.get('last_sequence')) is not int or entry['last_sequence'] < 0:
        return False
    segments = entry.get('segments')
    if not isinstance(segments, list):
        return False
    previous = 0
    for item in segments:
        if not isinstance(item, dict):
            return False
        for field, least in (('bytes', 0), ('count', 0), ('first', 1), ('last', 1)):
            if type(item.get(field)) is not int or item[field] < least:
                return False
        number = SEGMENT_ANY.fullmatch(item.get('name') or '')
        if not number or int(number.group(1)) <= previous or item['first'] > item['last']:
            return False
        previous = int(number.group(1))
    return True


def read_index(project):
    """The index, rebuilt from the lines whenever the cached one disagrees with the files."""
    path = _index_path(project)
    _refuse_symlink(path)
    cached = None
    if path.exists():
        try:
            value = record_json.loads(read_regular_text(path))
            if (not isinstance(value, dict) or value.get('schema_version') != SCHEMA_VERSION
                    or not isinstance(value.get('interviews'), dict)):
                raise ValueError('invalid index')
            cached = value
        except (OSError, ValueError, UnicodeDecodeError):
            cached = None
    if cached is None:
        return rebuild_index(project, tolerant=True)
    # The index is a cache: compare its segment list with the files, and rebuild when stale.
    # A cached damage mark is re-checked too, so a repaired interview becomes healthy again.
    stale = any(not _cache_entry_ok(entry) for entry in cached['interviews'].values())
    for interview_id in _interview_ids(project):
        if stale:
            break
        entry = cached['interviews'].get(interview_id)
        if entry is None:
            stale = True
            break
        try:
            pairs = _segments(project, interview_id)
        except Refusal:
            stale = True
            break
        names = [path.name for _, path in pairs]
        if names != [item['name'] for item in entry['segments']]:
            stale = True
            break
        # A crash after an append and before its index write leaves the same names with one
        # line fewer. The file's size moves on every append, so it catches that too.
        if any(item['bytes'] != path.stat().st_size for item, (_, path) in zip(entry['segments'], pairs)):
            stale = True
            break
    if stale:
        return rebuild_index(project, tolerant=True)
    return cached


def write_index(project, index):
    _atomic_json(_index_path(project), index)


def _index_entry(index, interview_id):
    return index['interviews'].setdefault(interview_id, {'last_sequence': 0, 'segments': []})


def list_ids(project):
    """Every interview of the project that has a record, oldest id first by name."""
    return _interview_ids(project)


# -- the interview record -------------------------------------------------------------------------
def read_interview(project, interview_id):
    path = interview_dir(project, interview_id) / RECORD
    _refuse_symlink(path)
    if not path.is_file():
        raise Refusal(404, 'not_found', 'Interview not found')
    try:
        record = record_json.loads(read_regular_text(path))
    except (OSError, ValueError, UnicodeDecodeError):
        raise Refusal(500, 'damaged', 'The interview record is unreadable.') from None
    try:
        return _check_record(record, interview_id)
    except ValueError:
        raise Refusal(500, 'damaged', 'The interview record is invalid.') from None


def write_interview(project, record):
    _atomic_json(interview_dir(project, record['id']) / RECORD, record)


def create(project, actor, label, intro, *, reissued_from=None, created_at=None):
    """A new, open interview of a project: its folder, its record and its index entry.

    ``reissued_from`` names the interview a "Start again" follows, if any. The caller serializes
    writes to the project's interviews folder (the service holds ``store.lock``; interviews are
    outside the task tracker and never take the project's coordination lock) and has already
    compared the label with the names it knows (``interview_links``).
    """
    label = check_label_form(label)
    intro = check_text(intro.strip() if isinstance(intro, str) else intro, INTRO_MAX, 'An intro')
    if reissued_from is not None:
        check_interview_id(reissued_from)
    if created_at is None:
        created_at = now_iso()
    else:
        _timestamp(created_at, 'interview time')
    root = interviews_root(project)
    root.mkdir(parents=True, exist_ok=True)
    interview_id = new_interview_id(project)
    record = {
        'schema_version': SCHEMA_VERSION,
        'id': interview_id,
        'project': Path(project).name,
        'created_at': created_at,
        'created_by': actor['id'],
        'inviter_name': actor['name'],
        'label': label,
        'intro': intro,
        'brief': '',
        'points': [],
        'state': 'open',
        'binding_confirmed_by': None,
        'binding_confirmed_at': None,
        'binding_confirmed_how': None,
        'reissued_from': reissued_from,
        'last_sequence': 0,
    }
    _check_record(record, interview_id)
    folder = root / interview_id
    folder.mkdir()
    try:
        write_interview(project, record)
        index = read_index(project)
        index['interviews'][interview_id] = {'last_sequence': 0, 'segments': []}
        write_index(project, index)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return dict(record)


def close(project, interview_id):
    """Close an interview: no line can be added to it, and it stays readable."""
    record = read_interview(project, interview_id)
    if record['state'] == 'closed':
        return record
    record['state'] = 'closed'
    write_interview(project, record)
    return record


def clear_binding_confirmation(project, interview_id):
    """Clear the interview folder's current binding confirmation (used on link re-issue).

    Returns ``(prior_copy, updated)``; when already unconfirmed, returns ``(None, record)``.
    """
    record = read_interview(project, interview_id)
    if record['binding_confirmed_at'] is None:
        return None, record
    prior = dict(record)
    record['binding_confirmed_by'] = None
    record['binding_confirmed_at'] = None
    record['binding_confirmed_how'] = None
    _check_record(record, interview_id)
    write_interview(project, record)
    return prior, record


def confirm_binding(project, interview_id, who, confirmed_at, how='button', *, replace=False):
    """Record on the interview folder who confirmed the binding, when, and how.

    Returns ``(prior_copy, updated)``; when the folder is already confirmed and ``replace`` is
    false, returns ``(None, record)`` without overwriting it. The caller keeps ``prior_copy`` to
    restore the folder if the companion web-state save fails.
    """
    if how not in BINDING_HOW:
        raise Refusal(422, 'invalid', 'Invalid binding confirmation method')
    if not isinstance(who, str) or not who.strip() or len(who) > 200:
        raise Refusal(422, 'invalid', 'Invalid confirmer')
    _plain_text(who, 'A confirmer')
    try:
        _timestamp(confirmed_at, 'interview binding time')
    except ValueError as error:
        raise Refusal(422, 'invalid', str(error)) from None
    record = read_interview(project, interview_id)
    if not replace and record['binding_confirmed_at'] is not None:
        return None, record
    prior = dict(record)
    record['binding_confirmed_by'] = who
    record['binding_confirmed_at'] = confirmed_at
    record['binding_confirmed_how'] = how
    _check_record(record, interview_id)
    write_interview(project, record)
    return prior, record


# -- lines ----------------------------------------------------------------------------------------
def _find_operation(lines, operation_id):
    for line in reversed(lines):
        if line['operation_id'] == operation_id:
            return line
    return None


def find_operation(project, interview_id, operation_id):
    """The existing line written under one operation id, or None."""
    check_operation_id(operation_id)
    read_interview(project, interview_id)
    return _find_operation(load_lines(project, interview_id), operation_id)


def open_question(lines):
    """The question that is still open: the last one asked, before any answer or skip; or None."""
    for line in reversed(lines):
        if line['kind'] == 'question':
            return line
        if line['kind'] in ('answer', 'skip'):
            return None
    return None


def _limits(values):
    merged = dict(LIMIT_DEFAULTS)
    merged.update(values or {})
    return merged


def _append(project, interview_id, line, limits_values):
    """Append one line: to a segment, then to the two caches (the index and the record).

    The line passes the same check a stored line passes on read (``_validate_line``) before any
    byte is written, so no writer can store a line that its own reader would refuse."""
    _validate_line(line, interview_id=interview_id)
    index = read_index(project)
    entry = _index_entry(index, interview_id)
    encoded = json.dumps(line, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8') + b'\n'
    segment = entry['segments'][-1] if entry['segments'] else None
    if segment is None or segment['count'] >= limits_values['segment_messages'] or \
            segment['bytes'] + len(encoded) > limits_values['segment_bytes']:
        number = int(SEGMENT_ANY.fullmatch(segment['name']).group(1)) + 1 if segment else 1
        name = '%06d' % number + SEGMENT_SUFFIX
        segment = {'name': name, 'bytes': 0, 'count': 0, 'first': line['sequence'],
                   'last': line['sequence']}
        entry['segments'].append(segment)
    path = interview_dir(project, interview_id) / segment['name']
    _refuse_symlink(path)
    with path.open('ab') as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    segment['bytes'] += len(encoded)
    segment['count'] += 1
    segment['last'] = line['sequence']
    entry['last_sequence'] = line['sequence']
    write_index(project, index)
    record = read_interview(project, interview_id)
    record['last_sequence'] = line['sequence']
    write_interview(project, record)


def _replay_or_lines(project, interview_id, operation_id, kind, content, author):
    """``(record, lines, None)`` to append to, or ``(record, None, stored)`` when the key is a retry.

    The key space is the interview's: a key is one line whoever sent it, so a retry of the same
    line answers with the stored one and any other use of the key is refused, as a room's post
    does. ``content`` is every field the sender chose (a question's ``text``; a note's ``points``;
    a summary's ``text`` and ``drafts``), and a retry must match all of them.
    """
    record = read_interview(project, interview_id)
    if record['state'] != 'open':
        raise Refusal(409, 'closed', 'This interview is closed; it can be read, not posted to.')
    lines = load_lines(project, interview_id)
    existing = _find_operation(lines, operation_id)
    if existing is not None:
        if (existing['kind'] == kind and existing['author']['id'] == author['id']
                and all(field in existing and existing[field] == value for field, value in content.items())):
            return record, None, dict(existing, replayed=True)
        raise Refusal(409, 'operation_reused',
                      'That operation id already wrote a different interview line.')
    return record, lines, None


def _next_line(lines, operation_id, kind, author, **fields):
    line = {'schema_version': SCHEMA_VERSION, 'sequence': (lines[-1]['sequence'] + 1) if lines else 1,
            'operation_id': operation_id, 'kind': kind, 'author': author, 'created_at': now_iso()}
    line.update(fields)
    return line


def _check_line_text(value, limit, what, *, empty=False):
    """A one-line text of a note or a point: at most ``limit`` characters, no line break, and the
    plain-text and reserved-prefix rules when it is not empty."""
    if not isinstance(value, str):
        raise Refusal(422, 'invalid', '%s must be text' % what)
    if '\n' in value or '\r' in value:
        raise Refusal(422, 'invalid', '%s must be one line' % what)
    if empty and not value.strip():
        if value:
            raise Refusal(422, 'invalid', '%s must be empty or say something' % what)
        return value
    return check_text(value, limit, what)


def check_points(points):
    """The brief's checklist: at most ``POINTS_MAX`` distinct one-line points (design 2.3)."""
    if not isinstance(points, list):
        raise Refusal(422, 'invalid', 'The brief points must be a list')
    if len(points) > POINTS_MAX:
        raise Refusal(422, 'too_many', 'A brief has at most %d points; this one has %d.' % (POINTS_MAX, len(points)))
    cleaned = []
    for point in points:
        point = _check_line_text(point, POINT_MAX, 'A brief point')
        if point in cleaned:
            raise Refusal(422, 'invalid', 'A brief point is listed twice.')
        cleaned.append(point)
    return cleaned


def set_brief(project, interview_id, brief, points):
    """The interviewer's brief and its checklist (design 2.2). An open interview only."""
    if not isinstance(brief, str):
        raise Refusal(422, 'invalid', 'A brief must be text')
    if brief:
        brief = check_text(brief, BRIEF_MAX, 'A brief')
    points = check_points(points)
    record = read_interview(project, interview_id)
    if record['state'] != 'open':
        raise Refusal(409, 'closed', 'This interview is closed; its brief can be read, not changed.')
    record['brief'] = brief
    record['points'] = points
    _check_record(record, interview_id)
    write_interview(project, record)
    return record


def _last_answer(lines):
    """The sequence of the newest guest answer, 0 when there is none."""
    return next((line['sequence'] for line in reversed(lines) if line['kind'] == 'answer'), 0)


def _since(lines, kind, sequence):
    return any(line['kind'] == kind and line['sequence'] > sequence for line in lines)


def post_ack(project, interview_id, text, operation_id, author, limits_values=None, *, session_link=None):
    """A short line with no question after a guest's answer: at most one per answer, never after a
    newer question (design 2.2). ``session_link`` is the link live when it is written (r3)."""
    operation_id = check_client_operation_id(operation_id)
    text = check_text(text, ACK_MAX, 'An acknowledgement')
    author = _check_member_author(author)
    _record, lines, replayed = _replay_or_lines(project, interview_id, operation_id, 'ack', {'text': text}, author)
    if replayed is not None:
        return replayed
    answered = _last_answer(lines)
    if not answered:
        raise Refusal(409, 'no_answer', 'An acknowledgement follows a guest answer; there is none yet.')
    if _since(lines, 'question', answered):
        raise Refusal(409, 'after_question', 'A question was asked since the last answer: nothing to acknowledge.')
    if _since(lines, 'ack', answered):
        raise Refusal(409, 'ack_limit', 'The last answer is acknowledged already: one acknowledgement per answer.')
    line = _next_line(lines, operation_id, 'ack', author, text=text, **_session(session_link))
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


def post_note(project, interview_id, points, operation_id, author, limits_values=None):
    """The interview notes (design 2.3): for points of the brief, ``open``, ``covered`` or ``not
    applicable`` and a one-line note. At most one after each guest answer; never shown to the guest."""
    operation_id = check_client_operation_id(operation_id)
    author = _check_member_author(author)
    if not isinstance(points, dict) or not points:
        raise Refusal(422, 'invalid', 'A note maps points of the brief to a status and a note.')
    record = read_interview(project, interview_id)
    cleaned = {}
    for point, entry in points.items():
        if point not in record['points']:
            raise Refusal(422, 'invalid', 'A note names a point that is not in the brief.')
        if not isinstance(entry, dict) or set(entry) != {'status', 'note'}:
            raise Refusal(422, 'invalid', 'Each point of a note takes exactly a status and a note.')
        if entry['status'] not in NOTE_STATUSES:
            raise Refusal(422, 'invalid', 'A point is open, covered or not applicable.')
        cleaned[point] = {'status': entry['status'],
                          'note': _check_line_text(entry['note'], NOTE_LINE_MAX, 'A note', empty=True)}
    _record, lines, replayed = _replay_or_lines(project, interview_id, operation_id, 'note',
                                                {'points': cleaned}, author)
    if replayed is not None:
        return replayed
    answered = _last_answer(lines)
    if not answered or _since(lines, 'note', answered):
        raise Refusal(409, 'note_limit', 'A note follows a guest answer: at most one after each answer.')
    line = _next_line(lines, operation_id, 'note', author, points=cleaned)
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


def check_drafts(drafts, points):
    """A summary's draft items, refused whole when one fails (design 2.5 step 5, [should-2 (4)])."""
    if not isinstance(drafts, list):
        raise Refusal(422, 'invalid', 'The draft items must be a list')
    if len(drafts) > DRAFTS_MAX:
        raise Refusal(422, 'too_many', 'A summary carries at most %d draft items; this one has %d.'
                      % (DRAFTS_MAX, len(drafts)))
    cleaned = []
    for draft in drafts:
        if not isinstance(draft, dict) or set(draft) != DRAFT_FIELDS:
            raise Refusal(422, 'invalid', 'A draft item takes exactly a kind, a title, a text and a point.')
        point = _check_line_text(draft['point'], POINT_MAX, 'A draft item point')
        if points and point not in points:
            raise Refusal(422, 'invalid', 'A draft item names a point that is not in the brief.')
        cleaned.append({'kind': check_item_kind(draft['kind']), 'title': check_title(draft['title']),
                        'text': check_text(draft['text'], DRAFT_TEXT_MAX, 'A draft item text'), 'point': point})
    return cleaned


def post_summary(project, interview_id, text, drafts, operation_id, author, limits_values=None, *,
                 session_link=None):
    """The end summary with its draft items (design 2.5): at most ``SUMMARIES_MAX`` (the first and
    three revisions). A summary that fails any check is refused whole. ``session_link`` is the link
    live when it is written: that link's guest alone sees, confirms and corrects it (r3)."""
    operation_id = check_client_operation_id(operation_id)
    text = check_text(text, SUMMARY_MAX, 'A summary')
    author = _check_member_author(author)
    record = read_interview(project, interview_id)
    drafts = check_drafts(drafts, record['points'])
    _record, lines, replayed = _replay_or_lines(project, interview_id, operation_id, 'summary',
                                                {'text': text, 'drafts': drafts}, author)
    if replayed is not None:
        return replayed
    made = sum(1 for line in lines if line['kind'] == 'summary')
    if made >= SUMMARIES_MAX:
        raise Refusal(409, 'summary_limit', 'An interview has at most %d summaries: the first and %d revisions.'
                      % (SUMMARIES_MAX, SUMMARIES_MAX - 1))
    line = _next_line(lines, operation_id, 'summary', author, text=text, revision=made + 1, drafts=drafts,
                      drafts_digest=drafts_digest(drafts), **_session(session_link))
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


def _session(session_link):
    """The ``session_link`` field of a member's ack or summary, or nothing when none is named."""
    return {} if session_link is None else {'session_link': check_link_id(session_link)}


def post_question(project, interview_id, text, operation_id, author, limits_values=None):
    """A member's question: the one open question of the interview (a second is refused)."""
    operation_id = check_client_operation_id(operation_id)
    text = check_text(text, QUESTION_MAX, 'A question')
    author = _check_member_author(author)
    _record, lines, replayed = _replay_or_lines(project, interview_id, operation_id, 'question', {'text': text}, author)
    if replayed is not None:
        return replayed
    if open_question(lines) is not None:
        raise Refusal(409, 'question_open', 'A question is still open: wait for the answer or the skip.')
    line = {'schema_version': SCHEMA_VERSION, 'sequence': (lines[-1]['sequence'] + 1) if lines else 1,
            'operation_id': operation_id, 'kind': 'question', 'author': author,
            'created_at': now_iso(), 'text': text}
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


def guest_post(project, interview_id, kind, text, operation_id, link_id, name, limits_values=None, *, now=None):
    """A guest's line under its link: an answer or a skip closes the open question (there must be
    one), a pause interrupts nothing and carries no text. A correction (step 3c, design 2.5) answers
    the end summary: there must be one, and an interview takes at most ``CORRECTIONS_MAX``."""
    if kind not in GUEST_KINDS:
        raise Refusal(422, 'invalid', 'A guest sends an answer, a skip, a pause or a correction.')
    link_id = check_link_id(link_id)
    author = _guest_author(link_id, name)
    operation_id = check_client_operation_id(operation_id)
    if kind == 'answer':
        text = check_text(text, ANSWER_MAX, 'An answer')
    elif kind == 'correction':
        text = check_text(text, ANSWER_MAX, 'A correction')
    elif not isinstance(text, str) or text != '':
        raise Refusal(422, 'invalid', 'A %s carries no text; send an empty text.' % kind)
    _record, lines, replayed = _replay_or_lines(project, interview_id, operation_id, kind, {'text': text}, author)
    if replayed is not None:
        return replayed
    if kind in ('answer', 'skip') and open_question(lines) is None:
        raise Refusal(409, 'no_open_question', 'No question is open; wait for the next one.')
    if kind == 'correction':
        if latest_summary(lines) is None:
            raise Refusal(409, 'no_summary', 'There is no summary to correct yet.')
        if sum(1 for line in lines if line['kind'] == 'correction') >= CORRECTIONS_MAX:
            raise Refusal(409, 'correction_limit',
                          'An interview takes at most %d corrections.' % CORRECTIONS_MAX)
    line = {'schema_version': SCHEMA_VERSION, 'sequence': (lines[-1]['sequence'] + 1) if lines else 1,
            'operation_id': operation_id, 'kind': kind, 'author': author, 'link_id': link_id,
            'created_at': now_iso() if now is None else epoch_iso(now), 'text': text}
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


# -- items and decisions (step 3b; design 2.5 step 6, plan section 7) ------------------------------
#: Design 2.5 and the interview page (verbatim).
ACCEPT_NOTICE = ("Drafted by an automated assistant from a guest's answers. Read the whole text "
                 'before accepting: it becomes a project record that agents act on.')
PREPARING_MESSAGE = 'The confirmed items are being prepared'
SUMMARY_CHANGED_MESSAGE = 'The summary changed: read it again'


def completion_marker(lines):
    """The ``items-complete`` marker, or None: items are served and decided only once it is there."""
    return next((line for line in reversed(lines) if line['kind'] == 'items-complete'), None)


def latest_summary(lines):
    return next((line for line in reversed(lines) if line['kind'] == 'summary'), None)


def progress(record, lines):
    """The progress line (design 2.3): "N of M covered", from the newest note; '' with no brief points."""
    points = record['points']
    if not points:
        return ''
    note = next((line for line in reversed(lines) if line['kind'] == 'note'), None)
    entries = note['points'] if note else {}
    covered = sum(1 for point in points
                  if point in entries and entries[point]['status'] in ('covered', 'not applicable'))
    return '%d of %d covered' % (covered, len(points))


def item_decision_operation(interview_id, sequence, action, content=None):
    """The deterministic id of one item decision, in the interview's own ``service-`` namespace, so
    no client key can occupy it (``check_client_operation_id``). As ``rooms.item_decision_operation``."""
    if content is None:
        return 'service-item-%s-%d-%s' % (interview_id, sequence, action)
    return 'service-item-%s-%d-%s-%s' % (interview_id, sequence, content, action)


def accept_identity(lines, interview_id, item):
    """The identity an acceptance of ``item`` uses now: its content and how many intents on it were
    cancelled, so a cancelled identity is never used again (``rooms.accept_identity``)."""
    cancelled = sum(1 for line in lines if line['kind'] == 'item-intent-cancel'
                    and line['target_sequence'] == item['sequence'])
    content = rooms.item_content_digest(item['title'], item['text'])
    if cancelled:
        content = '%s-c%d' % (content, cancelled)
    return item_decision_operation(interview_id, item['sequence'], 'accept', content=content)


def _item_view(line):
    view = {'sequence': line['sequence'], 'kind': 'item', 'stable_id': line['stable_id'],
            'item_kind': line['item_kind'], 'title': line['title'], 'text': line['text'],
            'point': line['point'], 'source_summary_sequence': line['source_summary_sequence'],
            'evidence': line['evidence'], 'provenance': line['provenance'], 'author': dict(line['author']),
            'created_at': line['created_at'], 'state': 'proposed', 'parent': None, 'record': None,
            'history': []}
    for name in ('accepted', 'rejected', 'amended', 'answered'):
        view[name + '_by'] = None
        view[name + '_at'] = None
    return view


def items_from_lines(lines):
    """The current item views, or None before the completion marker (design 2.5 step 6, I5). An
    item's decisions follow a room item's rules (``rooms.items_from_lines``), without moderation."""
    if completion_marker(lines) is None:
        return None
    items = {}
    for line in lines:
        if line['kind'] == 'item':
            items[line['sequence']] = _item_view(line)
        elif line['kind'] == 'item-event':
            target = items.get(line['target_sequence'])
            if target is None or target['state'] not in ('proposed', 'amended'):
                continue
            event = line['event']
            target['history'].append(rooms._item_event_view(line))
            target['state'] = line['state']
            stamp = {'accept': 'accepted', 'reject': 'rejected', 'amend': 'amended', 'answer': 'answered'}[event]
            target[stamp + '_by'] = dict(line['author'])
            target[stamp + '_at'] = line['created_at']
            if event == 'accept':
                target['record'] = dict(line['record'])
            elif event == 'amend':
                target['title'] = line['title']
                target['text'] = line['text']
                if 'parent' in line:
                    target['parent'] = line['parent']
            elif event == 'answer':
                target['text'] = line['text']
    return [items[key] for key in sorted(items)]


def _decisions_open(project, interview_id):
    """``(record, lines)`` of an interview whose items may be decided: closed by its confirm, with
    the completion marker written (C4). "Not them" closes an interview with no marker, so nothing
    in it is ever an item; an interview still open, or one whose items are still being written, is
    refused ``preparing``."""
    record = read_interview(project, interview_id)
    lines = load_lines(project, interview_id)
    if record['state'] != 'closed' or completion_marker(lines) is None:
        raise Refusal(409, 'preparing', PREPARING_MESSAGE)
    return record, lines


def current_item(lines, sequence):
    """The current view of item ``sequence`` (422 for a bad number, 404 for no such item); the routes'
    one way to it (r2, agy F5 note 1)."""
    if type(sequence) is not int or sequence < 1:
        raise Refusal(422, 'invalid', 'The item number must be a positive whole number')
    current = next((item for item in items_from_lines(lines) if item['sequence'] == sequence), None)
    if current is None:
        raise Refusal(404, 'not_found', 'No such item in this interview.')
    return current


def read_item(project, interview_id, sequence):
    """One current item view; 409 ``preparing`` before the marker, 404 for no such item."""
    lines = load_lines(project, interview_id)
    if completion_marker(lines) is None:
        raise Refusal(409, 'preparing', PREPARING_MESSAGE)
    return current_item(lines, sequence)


def decidable_item(project, interview_id, sequence, event):
    """The item a decision may act on, read under the caller's locks before any record is written
    (``rooms.decidable_item``)."""
    if event not in rooms.ITEM_EVENTS:
        raise Refusal(422, 'invalid', 'Unknown item decision')
    _record, lines = _decisions_open(project, interview_id)
    current = current_item(lines, sequence)
    if current['state'] not in ('proposed', 'amended'):
        raise Refusal(409, 'final', 'That item is already decided.')
    if event == 'accept' and current['item_kind'] == 'question':
        raise Refusal(400, 'invalid', 'A question is answered, not accepted.')
    if event == 'answer' and current['item_kind'] != 'question':
        raise Refusal(400, 'invalid', 'Only a question is answered.')
    return current


def read_item_for_decision(project, interview_id, sequence):
    """The item the endpoint's ``room-decision`` action decides (design 1.8 [S8]): a decision item of
    an interview whose binding a member confirmed (G12), still undecided."""
    record, lines = _decisions_open(project, interview_id)
    if not record['binding_confirmed_at']:
        raise Refusal(409, 'binding_unconfirmed', BINDING_UNCONFIRMED)
    return current_item(lines, sequence)


BINDING_UNCONFIRMED = ('Confirm that the right person used this interview link before accepting or '
                       'answering items.')


def add_items(project, interview_id, summary_sequence, provenance, limits_values=None):
    """Write the items of a confirmed summary, then the completion marker (design 2.5 step 6).

    Idempotent by stable id (``<interview>#<summary>:<index>``): a retry after a crash writes only
    the items that are missing, then the marker, and a call after the marker answers it. The summary
    must be the newest one (409 ``summary_changed``); a marker for another summary is 409 ``final``.
    The caller (the guest's confirm, or the next member read, step 3c) holds interview_lock and then
    store.lock and has checked the link."""
    limits = _limits(limits_values)
    provenance = _check_line_text(provenance, PROVENANCE_MAX, 'A provenance line')
    read_interview(project, interview_id)
    lines = load_lines(project, interview_id)
    summary = latest_summary(lines)
    if summary is None or summary['sequence'] != summary_sequence:
        raise Refusal(409, 'summary_changed', SUMMARY_CHANGED_MESSAGE)
    marker = completion_marker(lines)
    if marker is not None:
        if marker['summary_sequence'] != summary_sequence:
            raise Refusal(409, 'final', 'The items of another summary are written already.')
        return {'items': items_from_lines(lines), 'marker': marker, 'replayed': True}
    evidence = rooms.interview_evidence(interview_id, summary_sequence)
    written = {line['stable_id'] for line in lines if line['kind'] == 'item'}
    for index, draft in enumerate(summary['drafts']):
        stable_id = '%s#%d:%d' % (interview_id, summary_sequence, index)
        if stable_id in written:
            continue
        line = _next_line(lines, 'service-interview-item-%s-%d-%d' % (interview_id, summary_sequence, index),
                          'item', dict(SERVICE_AUTHOR), stable_id=stable_id, item_kind=draft['kind'],
                          title=draft['title'], text=draft['text'], point=draft['point'],
                          source_summary_sequence=summary_sequence, evidence=evidence, provenance=provenance)
        _append(project, interview_id, line, limits)
        lines.append(line)
    marker = {'schema_version': SCHEMA_VERSION, 'sequence': lines[-1]['sequence'] + 1,
              'operation_id': 'service-interview-complete-%s-%d' % (interview_id, summary_sequence),
              'kind': 'items-complete', 'summary_sequence': summary_sequence,
              'drafts_digest': summary['drafts_digest'], 'created_at': now_iso()}
    _append(project, interview_id, marker, limits)
    lines.append(marker)
    return {'items': items_from_lines(lines), 'marker': marker, 'replayed': False}


def intend_accept(project, interview_id, sequence, identity, author, record_kind, content, parent=None,
                  limits_values=None):
    """Write the accept intent before the tracker record (``rooms.intend_accept``, rounds 5-6): the
    identity, what it becomes, its content digest, the parent job and a nonce no read serves."""
    identity = check_operation_id(identity)
    author = _check_member_author(author)
    if record_kind not in rooms.RECORD_KINDS:
        raise Refusal(422, 'invalid', 'Unknown record kind')
    if not isinstance(content, str) or not rooms.CONTENT_DIGEST.fullmatch(content):
        raise Refusal(422, 'invalid', 'The intent needs the content digest it binds')
    if parent is not None and (not isinstance(parent, str) or not OPERATION_ID.fullmatch(parent)):
        raise Refusal(422, 'invalid', 'Invalid parent job id')
    _record, lines = _decisions_open(project, interview_id)
    if identity in rooms._cancelled_identities(lines):
        raise Refusal(409, 'cancelled', 'That acceptance was cancelled; reload the item and decide it afresh.')
    pending = rooms.pending_accept_intent(lines, sequence)
    if pending is not None:
        if pending['identity'] == identity:
            return dict(pending, replayed=True)
        raise Refusal(409, 'accepting', 'That item is being accepted; retry that acceptance.')
    current = current_item(lines, sequence)
    if current['state'] not in ('proposed', 'amended'):
        raise Refusal(409, 'final', 'That item is already decided.')
    fields = {'target_sequence': sequence, 'action': 'accept', 'identity': identity,
              'record_kind': record_kind, 'content': content, 'nonce': secrets.token_hex(8)}
    if parent is not None:
        fields['parent'] = parent
    line = _next_line(lines, 'service-intent-' + identity, 'item-intent', author, **fields)
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


def record_attempt(project, interview_id, sequence, identity, author, limits_values=None):
    """Log one further person's attempt on a pending intent before their tracker write; answers
    everyone who tried before them (``rooms.record_attempt``)."""
    author = _check_member_author(author)
    _record, lines = _decisions_open(project, interview_id)
    pending = rooms.pending_accept_intent(lines, sequence)
    if pending is None or pending['identity'] != identity:
        raise Refusal(409, 'accepting', 'That acceptance is no longer pending; reload the item.')
    authors = rooms.intent_authors(lines, identity)
    earlier = [dict(entry) for entry in authors if entry['id'] != author['id']]
    if any(entry['id'] == author['id'] for entry in authors):
        return earlier
    if len(authors) >= rooms.MAX_ATTEMPT_AUTHORS:
        raise Refusal(409, 'accepting', 'Too many people have tried to accept this item; a project owner '
                      'or coordinator cancels the acceptance first.')
    digest = hashlib.sha256(('%s\x1f%s' % (identity, author['id'])).encode('utf-8')).hexdigest()[:24]
    line = _next_line(lines, 'service-intent-attempt-' + digest, 'item-intent-attempt', author,
                      target_sequence=sequence, identity=identity)
    _append(project, interview_id, line, _limits(limits_values))
    return earlier


def cancel_intent(project, interview_id, sequence, reason, author, records=(), record_may_exist=True,
                  limits_values=None):
    """Cancel the pending accept intent of one item, naming the records its attempts are known to
    have written and whether one may exist (``rooms.cancel_intent``)."""
    reason = rooms.check_reason(reason)
    author = _check_member_author(author)
    records = sorted(set(records or ()))
    _record, lines = _decisions_open(project, interview_id)
    pending = rooms.pending_accept_intent(lines, sequence)
    if pending is None:
        raise Refusal(409, 'not_accepting', 'That item has no acceptance in progress.')
    line = _next_line(lines, 'service-intent-cancel-' + pending['identity'], 'item-intent-cancel', author,
                      target_sequence=sequence, identity=pending['identity'], reason=reason,
                      records=records, record_may_exist=bool(record_may_exist))
    _append(project, interview_id, line, _limits(limits_values))
    return dict(line, replayed=False)


def _decide_item(project, interview_id, sequence, event, operation_id, author, limits_values=None, text='',
                 title=None, record=None, parent=None):
    """Append one item-event after checking the item's current state (``rooms._decide_item``)."""
    operation_id = check_operation_id(operation_id)
    author = _check_member_author(author)
    if event not in rooms.ITEM_EVENTS:
        raise Refusal(422, 'invalid', 'Unknown item decision')
    _record, lines = _decisions_open(project, interview_id)
    existing = next((line for line in reversed(lines) if line['kind'] == 'item-event'
                     and line['operation_id'] == operation_id), None)
    if existing is not None:
        if (existing['target_sequence'] == sequence and existing['event'] == event and existing['text'] == text
                and existing.get('title') == title and existing['record'] == record
                and existing.get('parent') == parent):
            return dict(current_item(lines, sequence), replayed=True)
        raise Refusal(409, 'operation_reused', 'That operation id already wrote a different interview line.')
    if event == 'accept' and operation_id in rooms._cancelled_identities(lines):
        raise Refusal(409, 'cancelled', 'That acceptance was cancelled; reload the item and decide it afresh.')
    pending = rooms.pending_accept_intent(lines, sequence)
    if pending is not None and not (event == 'accept' and operation_id == pending['identity']):
        raise Refusal(409, 'accepting', 'That item is being accepted; retry that acceptance.')
    current = current_item(lines, sequence)
    if current['state'] not in ('proposed', 'amended'):
        raise Refusal(409, 'final', 'That item is already decided.')
    if event == 'accept':
        if current['item_kind'] == 'question':
            raise Refusal(400, 'invalid', 'A question is answered, not accepted.')
        if record is None:
            raise Refusal(422, 'invalid', 'An accepted item needs the record it became.')
        record = rooms.check_record(record, rooms.INTERVIEW_EVIDENCE)
        if record['evidence'] != current['evidence']:
            raise Refusal(422, 'invalid', 'The record pointer does not name this interview summary.')
        if not isinstance(text, str):
            raise Refusal(422, 'invalid', 'An acceptance note must be text')
        if text:
            text = check_text(text, ANSWER_MAX, 'An acceptance note')
    elif record is not None:
        raise Refusal(422, 'invalid', 'Only an acceptance carries a record pointer.')
    if event == 'answer':
        if current['item_kind'] != 'question':
            raise Refusal(400, 'invalid', 'Only a question is answered.')
        text = check_text(text, ANSWER_MAX, 'An answer')
    elif event == 'reject':
        text = rooms.check_reason(text)
    elif event == 'amend':
        title = check_title(title)
        text = check_text(text, DRAFT_TEXT_MAX, 'An amendment')
        if parent is not None:
            if current['item_kind'] != 'requirement':
                raise Refusal(422, 'invalid', 'Only a requirement item names a parent job')
            if not isinstance(parent, str) or not OPERATION_ID.fullmatch(parent):
                raise Refusal(422, 'invalid', 'Invalid parent job id')
        if current['title'] == title and current['text'] == text and (parent is None or parent == current['parent']):
            return dict(current, replayed=True)
    if event != 'amend' and parent is not None:
        raise Refusal(422, 'invalid', 'Only an amendment names a parent job')
    fields = {'target_sequence': sequence, 'event': event, 'state': rooms.ITEM_EVENTS[event], 'text': text,
              'record': record}
    if event == 'amend':
        fields['title'] = title
        if parent is not None:
            fields['parent'] = parent
    line = _next_line(lines, operation_id, 'item-event', author, **fields)
    _append(project, interview_id, line, _limits(limits_values))
    lines.append(line)
    return dict(current_item(lines, sequence), replayed=False)


def accept_item(project, interview_id, sequence, operation_id, author, record, text='', limits_values=None):
    return _decide_item(project, interview_id, sequence, 'accept', operation_id, author, limits_values,
                        text=text, record=record)


def reject_item(project, interview_id, sequence, operation_id, author, reason, limits_values=None):
    return _decide_item(project, interview_id, sequence, 'reject', operation_id, author, limits_values,
                        text=reason)


def amend_item(project, interview_id, sequence, operation_id, author, title, text, parent=None,
               limits_values=None):
    return _decide_item(project, interview_id, sequence, 'amend', operation_id, author, limits_values,
                        text=text, title=title, parent=parent)


def answer_item(project, interview_id, sequence, operation_id, author, text, limits_values=None):
    return _decide_item(project, interview_id, sequence, 'answer', operation_id, author, limits_values,
                        text=text)


def export_jsonl(lines):
    """The stored lines as JSON Lines (the caller passes them as a member reads them)."""
    return ''.join(json.dumps(line, ensure_ascii=False, sort_keys=True) + '\n' for line in lines)


def export_markdown(record, lines):
    """The interview as Markdown: the transcript without the decision bookkeeping, then the items."""
    out = ['# Interview: %s' % record['label'], '', '- Interview ID: %s' % record['id'],
           '- Project: %s' % record['project'], '- Invited by: %s' % record['inviter_name'],
           '- Progress: %s' % (progress(record, lines) or 'n/a'), '', '## Transcript', '']
    for line in lines:
        if line['kind'] in ITEM_LINE_KINDS:
            continue
        if line['kind'] == 'note':
            out.append('- #%d [note]: %s' % (line['sequence'], json.dumps(line['points'], ensure_ascii=False,
                                                                          sort_keys=True)))
        else:
            out.append('- #%d [%s] %s: %s' % (line['sequence'], line['kind'], line['author']['name'], line['text']))
    items = items_from_lines(lines)
    if items:
        out.extend(['', '## Items', '', ACCEPT_NOTICE, ''])
        for item in items:
            out.extend(['### #%d (%s, %s): %s' % (item['sequence'], item['item_kind'], item['state'], item['title']),
                        '', item['text'], '', 'Provenance: %s · %s' % (item['provenance'], item['evidence']), ''])
    return '\n'.join(out) + '\n'


# -- the guest stamps sidecar ---------------------------------------------------------------------
def read_guest_stamps(project, interview_id):
    """The saved idle stamp of the interview's guest session, or None when none was saved."""
    read_interview(project, interview_id)
    path = interview_dir(project, interview_id) / GUEST
    _refuse_symlink(path)
    if not path.is_file():
        return None
    try:
        value = record_json.loads(read_regular_text(path))
    except (OSError, ValueError, UnicodeDecodeError):
        raise Refusal(500, 'damaged', 'The guest stamps are unreadable.') from None
    try:
        return check_guest_stamps(value)
    except ValueError:
        raise Refusal(500, 'damaged', 'The guest stamps are invalid.') from None


def save_guest_stamps(project, interview_id, stamps):
    """Save the guest session's idle stamp beside the interview's record."""
    check_guest_stamps(stamps)
    read_interview(project, interview_id)
    _atomic_json(interview_dir(project, interview_id) / GUEST, stamps)


# -- its own backup file (backups/<name>.interviews.json) ------------------------------------------
def temp_files(project):
    """Relative names of any leftover non-symlink ``*.tmp`` files under ``.interviews/``."""
    root = interviews_root(project)
    if not root.exists():
        return []
    found = []
    for item in root.iterdir():
        if item.is_symlink():
            raise Refusal(500, 'damaged', 'An interviews entry is a symlink; refusing to use it.')
        if item.is_file() and TEMP_NAME.fullmatch(item.name):
            found.append(item.name)
        elif item.is_dir() and INTERVIEW_ID.fullmatch(item.name):
            for child in item.iterdir():
                if not child.is_symlink() and child.is_file() and TEMP_NAME.fullmatch(child.name):
                    found.append(item.name + '/' + child.name)
    return sorted(found)


def _backup_files(project):
    def read(path):
        try:
            return read_regular_text(path, raw=True)
        except ValueError:
            raise Refusal(500, 'damaged', 'Interview backup file %s is unreadable.' % path.name) from None

    root = interviews_root(project)
    if not root.exists():
        return None
    files = {}
    if not root.is_dir():
        raise Refusal(500, 'damaged', 'The project interviews path is not a folder.')
    index = root / INDEX
    _refuse_symlink(index)
    if index.is_file():
        files[INDEX] = read(index)
    for interview_id in _interview_ids(project):
        folder = interview_dir(project, interview_id)
        for name in (RECORD, GUEST):
            path = folder / name
            _refuse_symlink(path)
            if path.is_file():
                files[interview_id + '/' + name] = read(path)
            elif name == RECORD:
                raise Refusal(500, 'damaged', 'Interview %s has no record.' % interview_id)
        for number, path in _segments(project, interview_id):
            files[interview_id + '/' + path.name] = read(path)
        for item in folder.iterdir():
            if QUARANTINE_NAME.fullmatch(item.name):
                _refuse_symlink(item)
                files[interview_id + '/' + item.name] = read(item)
    return files


def backup_record(project):
    """The self-contained record for ``backups/<name>.interviews.json``, or None with no interviews.

    Every file is carried with its sha256 and byte count, so a restore can verify all of it
    before writing one byte. The caller holds the project's coordination lock; this function
    takes none.
    """
    files = _backup_files(project)
    if not files:
        return None
    encoded = {}
    for name, content in sorted(files.items()):
        encoded[name] = {'sha256': hashlib.sha256(content).hexdigest(), 'bytes': len(content),
                         'base64': base64.b64encode(content).decode('ascii')}
    return {'schema_version': SCHEMA_VERSION, 'status': 'complete',
            'project': Path(project).name, 'generated_at': now_iso(), 'files': encoded}


def _safe_relative(name):
    if not isinstance(name, str) or not name or name.startswith('/') or '\\' in name:
        raise ValueError('Invalid interviews backup path')
    parts = name.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('Invalid interviews backup path')
    if name == INDEX:
        return
    if len(parts) == 2 and INTERVIEW_ID.fullmatch(parts[0]) and (
            parts[1] in (RECORD, GUEST) or SEGMENT_NAME.fullmatch(parts[1])
            or QUARANTINE_NAME.fullmatch(parts[1])):
        return
    raise ValueError('Invalid interviews backup path')


def validate_backup(record):
    """Check an ``.interviews.json`` record completely, before any restore writes."""
    if not isinstance(record, dict) or set(record) != {'schema_version', 'status', 'project',
                                                       'generated_at', 'files'}:
        raise ValueError('Invalid interviews backup')
    if record['schema_version'] != SCHEMA_VERSION or record['status'] != 'complete':
        raise ValueError('Invalid interviews backup: not a complete interviews backup')
    if not isinstance(record['project'], str) or not record['project'].strip():
        raise ValueError('Invalid interviews backup project')
    _timestamp(record['generated_at'], 'interviews backup time')
    if not isinstance(record['files'], dict) or not record['files']:
        raise ValueError('Invalid interviews backup files')
    for name, item in record['files'].items():
        _safe_relative(name)
        if not isinstance(item, dict) or set(item) != {'sha256', 'bytes', 'base64'}:
            raise ValueError('Invalid interviews backup file entry')
        if not isinstance(item['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', item['sha256']):
            raise ValueError('Invalid interviews backup digest')
        if type(item['bytes']) is not int or item['bytes'] < 0:
            raise ValueError('Invalid interviews backup size')
        try:
            content = base64.b64decode(item['base64'], validate=True)
        except Exception:
            raise ValueError('Invalid interviews backup content') from None
        if len(content) != item['bytes'] or hashlib.sha256(content).hexdigest() != item['sha256']:
            raise ValueError('Interviews backup content does not match its digest (%s)' % name)
        if name.endswith('/' + RECORD):
            _backup_metadata(record['project'], name, content)
    return record


def _backup_metadata(project_id, name, content):
    try:
        metadata = _check_record(record_json.loads(content), name.split('/', 1)[0])
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('Invalid interview record %s: %s' % (name, error)) from None
    if metadata['project'] != project_id:
        raise ValueError('Interview backup record %s belongs to another project' % name)
    return metadata


def restore_files(project, record, *, project_id=None):
    """Write a validated interviews backup into a fresh destination's ``.interviews/``.

    All files are verified by :func:`validate_backup` first; this function only writes. The
    destination's ``.interviews/`` must be absent or empty: a restore never overwrites a live
    interviews folder. The restore step of the service (every unfinished link is revoked) is
    the caller's.
    """
    validate_backup(record)
    root = interviews_root(project)
    if root.exists():
        if not root.is_dir():
            raise ValueError('Restore destination has a non-folder interviews path')
        if any(root.iterdir()):
            raise ValueError('Restore destination already has interview files; refusing to overwrite them')
    items = sorted(record['files'].items(), key=lambda pair: (pair[0] == INDEX, pair[0]))
    restored = []
    for name, item in items:
        content = base64.b64decode(item['base64'], validate=True)
        if project_id is not None and name.endswith('/' + RECORD):
            metadata = _backup_metadata(record['project'], name, content)
            metadata['project'] = project_id
            content = (json.dumps(metadata, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
        restored.append((name, content))
    root.mkdir(parents=True, exist_ok=True)
    for name, content in restored:
        _atomic_write(root / name, content)
    return len(items)
