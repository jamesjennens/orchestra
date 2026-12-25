"""A decision with a dated action carries an owner and a due date (kittrial-5bb.748; PLAN-k748-r2).

Library only, pure: it reads no clock and no state. Callers pass ``now``, as program_decisions does.

``attention(row, now)`` gives one deadline-attention item for a decision row, or ``None``, by ONE ordered
branch table (the first branch that applies decides):

1.  not a decision (``decision_attest.is_decision``), or ``status == 'closed'``      -> None
2a. ``due_at`` set and unreadable (``lane_state.due_moment`` refuses it)             -> decision-due-unreadable
2b. ``due_at`` readable, ``now >= due``, with an assignee                            -> decision-due-overdue (the owner)
2c. ``due_at`` readable, ``now >= due``, no assignee                                 -> decision-due-overdue,
                                                                                         decision-owner-missing
2d. ``due_at`` readable, ``now < due``, no assignee                                  -> decision-owner-missing
2e. ``due_at`` readable, ``now < due``, with an assignee                             -> None
3.  no ``due_at``, no ``no-dated-action`` label, and the text names a date or slot   -> decision-due-missing
                                                                                         (+ decision-owner-missing)
-   anything else                                                                     -> None

The ``no-dated-action`` label suppresses ONLY branch 3: a row with a ``due_at`` is a dated action by definition.
The lint is advisory: it is computed on read, never stored, and it never blocks a write. The cheap checks come
first; the text scan runs only on branch 3's path, with patterns compiled at import, and stops at the first
matching rule.

The owner is the ``assignee`` field, stripped; a blank or non-string assignee is no owner. It must be the exact
actor id (an agent) or ``usr_`` id (a person) the reader is matched as (``claim_limit.actor_holds``).
"""
import re
from datetime import date

import lane_state
from decision_attest import is_decision

#: The reason codes, a contract that kittrial-5bb.665 reads (docs/CLI_CONTRACT.md). Do not rename.
DECISION_DUE_REASONS = ('decision-due-overdue', 'decision-due-missing', 'decision-owner-missing',
                        'decision-due-unreadable')
OVERDUE, MISSING, OWNER_MISSING, UNREADABLE = DECISION_DUE_REASONS[0], DECISION_DUE_REASONS[1], \
    DECISION_DUE_REASONS[2], DECISION_DUE_REASONS[3]
#: The label that clears a false positive of the text lint (branch 3 only).
SUPPRESS_LABEL = 'no-dated-action'

_A = re.ASCII
_I = re.ASCII | re.IGNORECASE
_MONTH_CI = (r'Jan(?:uary)?|Feb(?:ruary)?|Mar(?!ch)|Apr(?:il)?|June?|July?|Aug(?:ust)?'
             r'|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?')
#: Month names in any case, except ``May`` and ``March``, which match only as written (modal verb, verb).
_MONTH = r'(?:(?i:' + _MONTH_CI + r')|May|March)'
_DAY = r'(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?'
_TZ = r'(?:Z|UTC|GMT|BST|ET|EST|EDT|PT|PST|PDT|CT|CST|CDT|MT|MST|MDT|CET|CEST)'

#: PLAN-k748-r2 section 4, in order. R1 and R2 also carry the calendar (and, for R1, creation) checks below.
PATTERNS = (
    ('R1', re.compile(r'(?<![\w-])(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])'
                      r'(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?)?(?![\w-])', _A)),
    ('R2', re.compile(r'\b(?:by|on|until|before|due|after)\s+(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\w-])', _I)),
    ('R3', re.compile(r'\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b', _I)),
    ('R4', re.compile(r'\b(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)\.?\s+\d', _A)),
    ('R5', re.compile(r'\b' + _MONTH + r'\.?\s+' + _DAY + r'\b|\b' + _DAY + r'\s+' + _MONTH + r'\b', _A)),
    ('R6', re.compile(r'\b(?:by|on|until|before|after|due)\s+the\s+(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)\b', _I)),
    ('R7', re.compile(r'\b(?:tomorrow|tonight|this\s+(?:morning|afternoon|evening|weekend)|next\s+(?:week|month)'
                      r'|end\s+of\s+(?:the\s+)?(?:day|week|month))\b|(?-i:\b(?:EOD|EOW|COB)\b)', _I)),
    ('R8', re.compile(r'(?<![\w:])(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\s?' + _TZ + r'\b'
                      r'|\b(?:at|by|before|until|from)\s+(?<![\w:])(?:[01]?\d|2[0-3]):[0-5]\d\b', _I)),
    ('R9', re.compile(r'\b(?:release|deploy(?:ment)?|maintenance|change|cutover|go-live|freeze|blackout)'
                      r'\s+(?:slot|window)s?\b', _I)),
)
#: R2 has no year, so 02-29 counts; these months have fewer than 31 days.
_MAX_DAY = {2: 29, 4: 30, 6: 30, 9: 30, 11: 30}


def _created_day(value):
    """The UTC date part of ``created_at``, or ``None`` when it is unreadable (R1 then counts)."""
    try:
        return lane_state.parse_moment(value, 'created_at').date()
    except (ValueError, TypeError, OverflowError):
        return None


def _rule_matches(name, pattern, text, since):
    for match in pattern.finditer(text):
        if name == 'R1':
            try:
                day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                continue                       # not a calendar date (2027-02-30)
            if since is not None and day < since:
                continue                       # before the row was created: not a dated action
            return True
        if name == 'R2':
            if int(match.group(2)) > _MAX_DAY.get(int(match.group(1)), 31):
                continue                       # not a month and day (02-30, 04-31)
            return True
        return True
    return False


def names_date_or_slot(row):
    """True when the row's title or description names a date or slot (PLAN-k748-r2 section 4).

    Scans ``title + '\\n' + description`` only (never labels, comments or other fields) and stops at the first
    rule that matches.
    """
    title = row.get('title') if isinstance(row.get('title'), str) else ''
    description = row.get('description') if isinstance(row.get('description'), str) else ''
    text = title + '\n' + description
    since = _created_day(row.get('created_at'))
    return any(_rule_matches(name, pattern, text, since) for name, pattern in PATTERNS)


def _owner(row):
    assignee = row.get('assignee')
    return (assignee.strip() or None) if isinstance(assignee, str) else None


def _item(row, reasons, role='coordinator', recipient=None, due_at=None):
    return {'task': row['id'], 'role': role, 'recipient': recipient, 'source': None, 'due_at': due_at,
            'reasons': list(reasons)}


def attention(row, now):
    """One deadline item for a decision row, or ``None``. The branch table is in this module's docstring."""
    if not isinstance(row, dict) or not is_decision(row) or row.get('status') == 'closed':
        return None                                                    # 1
    owner = _owner(row)
    raw = row.get('due_at')
    if raw is not None and not (isinstance(raw, str) and not raw.strip()):
        try:
            due = lane_state.due_moment(raw) if isinstance(raw, str) else None
        except ValueError:
            due = None
        if due is None:
            return _item(row, [UNREADABLE])                            # 2a: due_at null, so it sorts last
        if now >= due:
            if owner:
                return _item(row, [OVERDUE], 'assignee', owner, raw)   # 2b
            return _item(row, [OVERDUE, OWNER_MISSING], due_at=raw)    # 2c
        if not owner:
            return _item(row, [OWNER_MISSING], due_at=raw)             # 2d
        return None                                                    # 2e
    labels = row.get('labels')
    if isinstance(labels, (list, tuple)) and SUPPRESS_LABEL in labels:
        return None                                                    # branch 3 suppressed
    if not names_date_or_slot(row):
        return None
    return _item(row, [MISSING] if owner else [MISSING, OWNER_MISSING])  # 3
