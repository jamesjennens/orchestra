"""The merge gate: an approve on the head being merged (kittrial-5bb.750, slice 2).

One decision, made under the project lock before any slot or context read, for every
``merge-acquire``: fresh, on every cache or journal replay, on the host and on the web.

* :func:`task_gate` is the head-independent and actor-independent part: the hold (and
  an unreadable chain), closure, the approved head, and, with that installation rule on,
  independent approval. The review read (``review TASK``, the brief, the HTTP brief)
  reports exactly what it returns, as the ``merge_gate`` block, so the read and the gate
  cannot drift apart.
* :func:`decide` is the whole acquire decision. It judges the :class:`GateInputs` it is
  given and reads no installation file. The endpoint builds those inputs under the
  project lock with :func:`locked_inputs`; a direct library caller passes its own.
* ``<project>/.merge-gate.json`` holds the project's ``premerge_requires_head`` setting.
  :func:`settings` is its one reader: only an absent file reads off, and anything else
  it cannot accept reads ON (fail closed), with a warning naming the file.

The module is new so that the existing ``review_workflow`` -> ``coordination`` import
order stays as it is: it imports both, and neither imports it at module import time.
"""
import base64
import datetime
import json
import re
from collections import namedtuple
from pathlib import Path

import record_json

#: The project's gate setting file, beside ``.claiming.json``.
GATE_FILE = '.merge-gate.json'
#: The largest setting file the reader accepts; a larger one is damaged (it reads on).
SETTING_LIMIT = 4096
#: The longest ``set_by`` (and copied ``previous`` text) the setter writes.
TEXT_LIMIT = 200
VIAS = ('host', 'web')
RECORD_KEYS = frozenset(('schema_version', 'premerge_requires_head', 'set_by', 'set_at', 'set_via',
                         'previous'))
PREVIOUS_KEYS = frozenset(('premerge_requires_head', 'set_by', 'set_at', 'set_via'))
#: A head is a full commit id: 40 (SHA-1) or 64 (SHA-256) hex digits, either case, never trimmed.
HEAD_PATTERN = re.compile(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}')
#: The gate's own refusal codes. On the host these answer rc 2 with the ``coordinator-rule``
#: marker; the installation-rule refusals keep base's raise there (Q13 default).
MARKED_CODES = ('held', 'chain-unreadable', 'task-row', 'task-closed', 'head-required', 'not-approved')
INSTALLATION_RULE = 'installation-rule'
TRIM_WARNING = ("the previous setting's set_by/set_at was changed to fit the file: cut to 200 characters, "
                'or a lone surrogate replaced with U+FFFD')

#: What :func:`decide` judges: the two installation rules, the operator allowlist and the
#: owner registry. ``owners`` is base's LAZY loader (a callable), never its contents.
GateInputs = namedtuple('GateInputs', 'coordinator_writes independent_approval operators owners')
#: The decision one request is answered with. ``head`` is lowercased (None when headless);
#: ``rules`` are the inputs it judged, which the effect uses instead of reloading them.
Decision = namedtuple('Decision', 'task head approved_head rules')


def _refusal_classes():
    from review_workflow import CoordinatorRuleRefusal, MergeHoldRefusal
    return CoordinatorRuleRefusal, MergeHoldRefusal


def approval_refusal(sentence, code):
    """A :class:`MergeApprovalRefusal` carrying ``merge_gate_code``."""
    from review_workflow import MergeApprovalRefusal
    error = MergeApprovalRefusal(sentence)
    error.merge_gate_code = code
    return error


def is_marked(error):
    """Whether a host ``merge-acquire`` refusal answers rc 2 with the marker (Q13 default)."""
    _, MergeHoldRefusal = _refusal_classes()
    code = getattr(error, 'merge_gate_code', None)
    if code in MARKED_CODES:
        return True
    return code is None and isinstance(error, MergeHoldRefusal)


# ------------------------------------------------------------------ the head field
def check_head(value):
    """The ``head`` of a merge-acquire: a full commit id, or ``ValueError`` (an invalid request).

    It is not trimmed, so a prefix, whitespace, a short id or a non-hex character is
    refused; ``null`` and the empty string are refused too (leave the key out to omit it).
    """
    if not isinstance(value, str) or HEAD_PATTERN.fullmatch(value) is None:
        raise ValueError('Invalid head: give the full commit id being merged (40 or 64 hex digits, '
                         'nothing else); leave head out to acquire without a head check')
    return value


# ------------------------------------------------------------------ the setting
def setting_path(project):
    return Path(project) / GATE_FILE


def _serialized(record):
    """The bytes :func:`coordination.atomic` writes for ``record``."""
    return json.dumps(record, ensure_ascii=False, sort_keys=True).encode('utf-8')


def _valid_previous(value):
    return (value is None or (isinstance(value, dict) and set(value) == PREVIOUS_KEYS
                              and type(value['premerge_requires_head']) is bool
                              and isinstance(value['set_by'], str) and isinstance(value['set_at'], str)
                              and value['set_via'] in VIAS))


def classify(raw):
    """``(record, None)`` for a valid setting file's bytes, else ``(None, why)``.

    The ONE damage test, used by the live reader and by the backup collector alike, in
    the reader's order: over :data:`SETTING_LIMIT` bytes, strict UTF-8, JSON, then the
    exact keys and types.
    """
    if not isinstance(raw, (bytes, bytearray)):
        return None, 'not bytes'
    if len(raw) > SETTING_LIMIT:
        return None, 'larger than %d bytes' % SETTING_LIMIT
    try:
        text = bytes(raw).decode('utf-8')
    except UnicodeError:
        return None, 'not UTF-8 text'
    try:
        record = record_json.loads(text)
    except (ValueError, RecursionError):
        return None, 'not JSON'
    if not isinstance(record, dict):
        return None, 'not a JSON object'
    if set(record) != RECORD_KEYS:
        return None, 'not exactly the keys %s' % ', '.join(sorted(RECORD_KEYS))
    if type(record['schema_version']) is not int or record['schema_version'] != 1:
        return None, 'schema_version is not 1'
    if type(record['premerge_requires_head']) is not bool:
        return None, 'premerge_requires_head is not true or false'
    if not isinstance(record['set_by'], str) or not isinstance(record['set_at'], str):
        return None, 'set_by or set_at is not text'
    if record['set_via'] not in VIAS:
        return None, 'set_via is not host or web'
    if not _valid_previous(record['previous']):
        return None, 'previous is not null or a valid earlier setting'
    return record, None


def settings(project):
    """``{premerge_requires_head, source[, warning]}`` for one project (Q11: fail closed).

    Only a genuinely absent file reads off (``source: 'default'``). A symlink (dangling
    or not), a FIFO, an over-limit file, a read error, or bytes :func:`classify` refuses
    read ON (``source: 'damaged'``) with a warning naming the file. A damaged gate
    setting must never open the gate.
    """
    path = setting_path(project)
    from regular_file import read_regular_text
    try:
        raw = read_regular_text(path, limit=SETTING_LIMIT, raw=True)
    except FileNotFoundError:
        return {'premerge_requires_head': False, 'source': 'default'}
    except (OSError, ValueError) as error:
        return _damaged(path, error.__class__.__name__)
    record, why = classify(raw)
    if record is None:
        return _damaged(path, why)
    return {'premerge_requires_head': record['premerge_requires_head'], 'source': 'record'}


def _damaged(path, why):
    return {'premerge_requires_head': True, 'source': 'damaged',
            'warning': ('the merge-gate setting %s cannot be read (%s), so premerge_requires_head reads as ON '
                        'until an operator sets it again with `admin.py merge-gate`' % (path, why))}


def fit_previous_text(value):
    """``value`` as ``previous`` keeps it: lone surrogates as U+FFFD, then at most 200 characters."""
    fitted = ''.join('�' if 0xD800 <= ord(char) <= 0xDFFF else char for char in value)
    if len(fitted) > TEXT_LIMIT:
        fitted = fitted[:TEXT_LIMIT - 1] + '…'
    return fitted


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def write(project, value, actor, via, at=None):
    """Set ``premerge_requires_head``; the caller holds the project's coordination lock.

    The full actor string must encode as strict UTF-8, checked BEFORE it is stripped or
    cut to 200 characters. A previous valid record moves to ``previous``, its ``set_by``
    and ``set_at`` passed through :func:`fit_previous_text`; ``previous_trimmed`` says
    whether either changed on the way. The record must read back as itself (the same
    test as a restore) before it is written with ``coordination.atomic``.
    """
    if type(value) is not bool:
        raise ValueError('premerge_requires_head must be true or false')
    if not isinstance(actor, str):
        raise ValueError('Setting the merge gate needs the actor who sets it')
    try:
        actor.encode('utf-8')
    except UnicodeError:
        raise ValueError('the actor name cannot be stored as UTF-8') from None
    set_by = actor.strip()[:TEXT_LIMIT]
    if not set_by:
        raise ValueError('Setting the merge gate needs the actor who sets it')
    if via not in VIAS:
        raise ValueError('The merge-gate setting route must be host or web')
    path = setting_path(project)
    before = settings(project)
    current = None
    from regular_file import read_regular_text
    if before['source'] == 'record':
        current, _ = classify(read_regular_text(path, limit=SETTING_LIMIT, raw=True))
    previous = None
    trimmed = False
    if current is not None:
        previous = {'premerge_requires_head': current['premerge_requires_head'],
                    'set_by': fit_previous_text(current['set_by']),
                    'set_at': fit_previous_text(current['set_at']),
                    'set_via': current['set_via']}
        trimmed = previous['set_by'] != current['set_by'] or previous['set_at'] != current['set_at']
    record = {'schema_version': 1, 'premerge_requires_head': value, 'set_by': set_by,
              'set_at': at if isinstance(at, str) and at else _now(), 'set_via': via, 'previous': previous}
    try:
        candidate = _serialized(record)
    except Exception:  # noqa: BLE001 - any failure to produce bytes refuses the write
        raise ValueError('the merge-gate setting cannot be stored as UTF-8') from None
    if classify(candidate)[0] != record:
        raise ValueError('the merge-gate setting would not read back as itself; nothing was written')
    from coordination import atomic
    atomic(path, record)
    answer = {'premerge_requires_head': value, 'source': 'record', 'set_by': set_by,
              'set_at': record['set_at'], 'set_via': via, 'previous': previous,
              'old_value': before['premerge_requires_head'], 'old_source': before['source'],
              'previous_trimmed': trimmed}
    if trimmed:
        answer['warning'] = TRIM_WARNING
    return answer


# ------------------------------------------------------------------ backup and restore
def backup_record(project):
    """The entry a coordination backup carries for the setting, or None when there is none.

    The ORIGINAL bytes decide. Damaged bytes are carried verbatim (``{"text"}``, or
    ``{"base64"}`` when not UTF-8). A valid record R is carried as a record only when the
    bytes ``atomic`` would write for R exist and classify as R; otherwise the original
    text is carried, so a live-valid file never stops a backup and reads the same after a
    restore. A link or another non-regular file is refused.
    """
    path = setting_path(project)
    from regular_file import read_regular_text
    try:
        raw = read_regular_text(path, raw=True)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError('The merge-gate setting file cannot be read: %s' % error) from None
    record, _ = classify(raw)
    if record is not None:
        try:
            candidate = _serialized(record)
        except Exception:  # noqa: BLE001 - no candidate bytes: carry the original text
            candidate = None
        if candidate is not None and classify(candidate)[0] == record:
            return record
    try:
        return {'text': raw.decode('utf-8')}
    except UnicodeError:
        return {'base64': base64.b64encode(raw).decode('ascii')}


DAMAGED_KEYS = ({'text'}, {'base64'})


def restore_record(value):
    """Validate one backup entry before anything is restored; refuse what this kit cannot write."""
    if isinstance(value, dict) and set(value) in DAMAGED_KEYS:
        if set(value) == {'text'}:
            if not isinstance(value['text'], str):
                raise ValueError('Invalid merge-gate backup text')
            try:
                value['text'].encode('utf-8')
            except UnicodeError:
                raise ValueError('the backup text cannot be stored as UTF-8') from None
        else:
            if not isinstance(value['base64'], str):
                raise ValueError('Invalid merge-gate backup bytes')
            try:
                base64.b64decode(value['base64'], validate=True)
            except (ValueError, TypeError):
                raise ValueError('Invalid merge-gate backup bytes') from None
        return value
    if not isinstance(value, dict):
        raise ValueError('Invalid merge-gate backup entry')
    try:
        candidate = _serialized(value)
    except Exception:  # noqa: BLE001
        raise ValueError('the record cannot be stored as UTF-8') from None
    if classify(candidate)[0] != value:
        raise ValueError('the merge-gate backup record would not read back as itself')
    return value


def restore_write(project, value):
    """Write a validated entry: a record with ``atomic``, a damaged form byte for byte."""
    value = restore_record(value)
    path = setting_path(project)
    if isinstance(value, dict) and set(value) in DAMAGED_KEYS:
        data = (value['text'].encode('utf-8') if 'text' in value
                else base64.b64decode(value['base64'], validate=True))
        # Byte for byte, as the .claiming.json restore writes a damaged form, so it
        # still reads damaged (ON) afterwards and never as the off default.
        import os
        temporary = path.with_suffix('.tmp')
        temporary.write_bytes(data)
        os.replace(temporary, path)
        return
    from coordination import atomic
    atomic(path, value)


# ------------------------------------------------------------------ the decision
def approved_head(issue, operators=None, journal=None):
    """``(commit_lower, None)``, or ``(None, reason)``: raw C3, closure not judged."""
    from review_workflow import approved_head as head
    return head(issue, operators, journal=journal)


def task_gate(issue, operators, journal, *, independent_approval, owners, task=None):
    """``{approved_head, contribution, refusal}`` (and the private ``cause``) for one task row.

    In order: the hold (``held``/``chain-unreadable``), closure (``task-closed``), the
    approved head (``not-approved``), then, only with ``independent_approval`` on,
    independence (``not-independent``). ``approved_head`` is raw: a closed task keeps
    its approved commit, and only ``refusal`` says it is closed. ``cause`` is the
    exception :func:`decide` re-raises; it is never part of the public block.
    """
    CoordinatorRuleRefusal, MergeHoldRefusal = _refusal_classes()
    from coordination import require_unheld_merge_task
    task = task if task is not None else issue.get('id')
    result = {'approved_head': None, 'contribution': None, 'refusal': None, 'cause': None}
    try:
        require_unheld_merge_task(issue, task, operators, journal)
    except MergeHoldRefusal as error:
        code = getattr(error, 'merge_gate_code', None) or 'held'
        result['refusal'] = {'code': code, 'sentence': str(error)}
        result['cause'] = error
        return result
    head, reason, contribution = _approval(issue, operators, journal)
    result['approved_head'], result['contribution'] = head, contribution
    if issue.get('status') == 'closed':
        error = approval_refusal(CLOSED % task, 'task-closed')
        result['refusal'] = {'code': 'task-closed', 'sentence': str(error)}
        result['cause'] = error
        return result
    if head is None:
        error = approval_refusal(NO_APPROVED_HEAD % (task, reason), 'not-approved')
        result['refusal'] = {'code': 'not-approved', 'sentence': str(error)}
        result['cause'] = error
        return result
    if independent_approval:
        from review_workflow import require_independent_approval
        try:
            require_independent_approval(issue, 'merge-acquire', task, operators=operators, owners=owners,
                                         journal=journal)
        except CoordinatorRuleRefusal as error:
            result['refusal'] = {'code': 'not-independent', 'sentence': str(error)}
            result['cause'] = error
    return result


def _approval(issue, operators, journal):
    """``(head, reason, contribution_id)`` for the read block and the gate."""
    from review_workflow import approval_summary
    return approval_summary(issue, operators, journal=journal)


CLOSED = ('merge-acquire refused for %s: the task is closed (task-closed). Closure usually means abandoned or '
          'superseded, so merging it needs a deliberate act: reopen the task, then acquire again.')
NO_APPROVED_HEAD = ('merge-acquire refused for %s: no head is approved (not-approved): %s. The merge slot is '
                    'taken only for the approved head of the current contribution.')
WRONG_HEAD = ('merge-acquire refused for %s: head %s is not the approved head (not-approved); the approved head '
              'is %s. The merge slot is taken only for the approved head of the current contribution.')
HEAD_REQUIRED = ('merge-acquire refused for %s: this project requires the head being merged; supply head, the '
                 'full commit id of the approved revision (head-required). The merge slot is not taken.')
COORDINATOR_WRITES = ('merge-acquire refused: the installation setting coordinator_writes is on, so only a '
                      'listed operator of this project may take the merge slot (or an actor of a listed '
                      "operator's principal), and %s is neither. An operator turns the rule off with "
                      '`admin.py coordinator-rules off --rule coordinator_writes --actor OPERATOR`.')


def _tag(error, code):
    error.merge_gate_code = code
    return error


def decide(payload, actor, run, project, *, inputs, verified_web_authority=False):
    """The whole merge-acquire decision, or a raise. Reads no installation file.

    0. ``inputs`` are judged as given (:func:`locked_inputs` on the endpoint paths, the
       caller's own arguments for a direct library call). ``inputs.owners`` stays lazy.
    1. The installation rules: ``coordinator_writes`` (skipped for verified web
       authority, as at base). Every installation-rule raise is tagged
       ``installation-rule``, a raise from the owner loader included.
    2. The exact task row (kittrial-jszp): tagged ``task-row``, class and sentence kept.
    3. The project setting: no head with it on refuses ``head-required``. No head with
       it off judges the hold and, with that rule on, independent approval, as at base.
    4. :func:`task_gate`: any refusal refuses (a hold as ``MergeHoldRefusal``, the
       independence refusal as base raised it, tagged ``installation-rule``).
    5. ``approved_head == head.lower()``, or ``not-approved`` naming both.
    """
    CoordinatorRuleRefusal, _ = _refusal_classes()
    task = payload['task']
    head = payload.get('head')
    if head is not None:
        check_head(head)
    if inputs.coordinator_writes and not verified_web_authority:
        from review_workflow import listed_operator_actor, named_rule_actor
        try:
            if not listed_operator_actor(actor, inputs.operators, inputs.owners):
                raise CoordinatorRuleRefusal(COORDINATOR_WRITES % named_rule_actor(actor))
        except CoordinatorRuleRefusal as error:
            raise _tag(error, INSTALLATION_RULE)
    from lifecycle import read_event_rows
    from coordination import merge_task_row, require_unheld_merge_task
    rows = read_event_rows(run)
    try:
        issue = merge_task_row(rows, task)
    except CoordinatorRuleRefusal as error:
        raise _tag(error, 'task-row')
    if head is None:
        if settings(project)['premerge_requires_head']:
            raise approval_refusal(HEAD_REQUIRED % task, 'head-required')
        require_unheld_merge_task(issue, task, inputs.operators, project)
        if inputs.independent_approval:
            from review_workflow import require_independent_approval
            try:
                require_independent_approval(issue, 'merge-acquire', task, operators=inputs.operators,
                                             owners=inputs.owners, journal=project)
            except CoordinatorRuleRefusal as error:
                raise _tag(error, INSTALLATION_RULE)
        return Decision(task, None, None, inputs)
    gate = task_gate(issue, inputs.operators, project, independent_approval=inputs.independent_approval,
                     owners=inputs.owners, task=task)
    refusal = gate['refusal']
    if refusal is not None:
        cause = gate['cause']
        if refusal['code'] == 'not-independent':
            raise _tag(cause, INSTALLATION_RULE)
        if getattr(cause, 'merge_gate_code', None) is None:
            _tag(cause, refusal['code'])
        raise cause
    if gate['approved_head'] != head.lower():
        raise approval_refusal(WRONG_HEAD % (task, head, gate['approved_head']), 'not-approved')
    return Decision(task, head.lower(), gate['approved_head'], inputs)


def locked_inputs(root, path, warnings, owner_rule):
    """The :class:`GateInputs` an endpoint path judges, read under its project lock.

    The installation rules (a malformed value reads off with a warning, as at base), the
    operator list with base's tolerance (``ConfigurationUnreadable`` gives ``None`` and
    one warning), and the owner registry as base's LAZY loader for ``owner_rule``. It
    never opens ``.sessions.json`` itself. Read through the endpoint's own names, so one
    spy there sees every load of a request.
    """
    import endpoint
    rules = endpoint.configured_coordinator_rules(root, warnings=warnings)
    try:
        operators = endpoint.configured_operators(root)
    except endpoint.ConfigurationUnreadable as error:
        warnings.append('deployment operators unreadable, so operator voids are not applied: '
                        + str(error)[:160])
        operators = None
    return GateInputs(bool(rules['coordinator_writes']), bool(rules['independent_approval']), operators,
                      endpoint.owner_loader(path, owner_rule))


def read_block(issue, operators, journal, *, independent_approval=False, owners=None):
    """The public ``merge_gate`` block of the single-task reads (``review TASK``, the brief).

    ``{approved_head, refusal, contribution, premerge_requires_head}``, computed by
    :func:`task_gate`. It never raises for a refusal: a read answers fail-closed.
    """
    gate = task_gate(issue, operators, journal, independent_approval=independent_approval, owners=owners)
    return {'approved_head': gate['approved_head'], 'refusal': gate['refusal'],
            'contribution': gate['contribution'],
            'premerge_requires_head': settings(journal)['premerge_requires_head'] if journal is not None
            else False}


#: r3 (C-R750S2-20): the one form of an approved head a reader accepts: lower-case, 40 or 64 hex.
CANONICAL_HEAD = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')


def brief_carries(block):
    """Whether the brief (and so the HTTP brief) carries ``block`` (r2 addendum 1, MUST 13c).

    Only a block that approves a head: an explicit null ``refusal`` and a string
    ``approved_head``. A refusing block stays out of the brief, whose size is bounded; its
    absence means "cannot approve" to every consumer, and ``review TASK`` carries it whole.
    """
    return (isinstance(block, dict) and 'refusal' in block and block['refusal'] is None
            and isinstance(block.get('approved_head'), str))


def block_approves(block, head):
    """Whether a ``merge_gate`` block from a server approves ``head`` (fail closed).

    A missing or null block, a non-object, a block WITHOUT a ``refusal`` member (r2,
    C-R750S2-02: an omitted refusal is not a clearance), a refusal that is not null, or an
    ``approved_head`` that is not canonical (lower-case 40 or 64 hex, r3) or does not match:
    none of these approve.
    """
    if not isinstance(block, dict) or 'refusal' not in block or block['refusal'] is not None:
        return False
    approved = block.get('approved_head')
    # r3 (C-R750S2-20): only a CANONICAL approved_head (lower-case 40 or 64 hex, as the producer
    # writes it) can approve, compared as sent; client.premerge applies the same rule.
    return (isinstance(approved, str) and CANONICAL_HEAD.fullmatch(approved) is not None
            and isinstance(head, str) and approved == head.lower())
