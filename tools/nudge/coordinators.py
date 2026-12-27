"""The coordinator watch (kittrial-5bb.747; docs/NUDGE_CARRIER.md, "Coordinator watch"): a library.

It wakes a coordinator session whose own dated items have passed, and says when that session is gone. It runs
outside the session, as the same host user, and reads only the files its config names and the tmux panes it is
given: never a task, a comment or the board. What it types is one fixed line (``nudge_messages.COORDINATOR_TEXTS``),
only into an empty input box, under one lock, with its intent on disk before each key. It never presses Enter
twice and never clears a box. Its reports hold labels, closed codes, times and counts, never pane or file content.

The terminal is an adapter's (``supervisor.TmuxTerminal``); clocks, log and boot id are passed in, so tests fake them.
"""
import copy
import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import nudge_messages  # noqa: E402
import pane_classifier  # noqa: E402
import send_lock  # noqa: E402
import trusted_files  # noqa: E402
from trusted_files import Missing, Unsafe, WriteFailed  # noqa: E402

LABEL = re.compile(r'[A-Za-z0-9_.-]{1,64}')
#: The harness goes inside a tmux format, so nothing that a format could read as syntax is accepted.
HARNESS = re.compile(r'[A-Za-z0-9_.-]{1,64}')
MAX_ENTRIES = 50
SOURCE_LIMIT = 262144
STATE_LIMIT = 1024 * 1024
TASK_LIMIT = 128
HOUR = 3600
#: More than this between the wall and the monotonic clock is a step (or a suspend).
STEP_LIMIT = 60
FUTURE_LIMIT = 300
REMIND = 6 * HOUR
HUMAN_QUIET = 10
MIN_BUDGET = 1
CALL_LIMIT = 5
SEQUENCE_BUDGET = 40
VERIFY_SECONDS, VERIFY_EVERY = 5, 0.25
SUBMIT_SECONDS, SUBMIT_EVERY = 10, 1
SOURCES = ('snooze', 'due')
NOT_WATCHED = 'not-watched (other host)'


class ConfigError(Exception):
    """The coordinators part of the config is refused. The sentence names an entry by its position only."""


# --- times -----------------------------------------------------------------------------------------------------

TIME = re.compile(r'([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,6}))?)?'
                  r'(Z|[+-][0-9]{2}:[0-9]{2})')


def parse_time(text):
    """The UTC instant of a strict ISO time with an offset (seconds may be left out), or ``None``."""
    found = TIME.fullmatch(text) if isinstance(text, str) else None
    if found is None:
        return None
    year, month, day, hour, minute, second, part, zone = found.groups()
    away = timedelta(0)
    if zone != 'Z':
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        if hours > 23 or minutes > 59:
            return None
        away = timedelta(hours=hours, minutes=minutes) * (-1 if zone[0] == '-' else 1)
    try:
        local = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0),
                         int((part or '0').ljust(6, '0')), tzinfo=timezone.utc)
        return local - away
    except (ValueError, OverflowError):
        return None


def utc(wall):
    return datetime.fromtimestamp(wall, timezone.utc)


def stamp(wall):
    return utc(wall).strftime('%Y-%m-%dT%H:%M:%SZ')


#: One reading of the clocks. ``boot`` is the kernel's boot id, or ``None`` when it cannot be read.
Now = namedtuple('Now', 'wall mono boot')


def read_boot_id():
    if os.name != 'posix':
        return None
    try:
        with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as handle:
            return handle.read(64).strip() or None
    except (OSError, ValueError):
        return None


def anchor(now, **more):
    return dict({'wall': now.wall, 'mono': now.mono, 'boot_id': now.boot}, **more)


def same_boot(record, now):
    """Two readings with no boot id count as one boot: a reboot between them sets the clocks apart, and ``stepped`` or a
    monotonic clock that ran backwards shows it."""
    return record['boot_id'] == now.boot


def stepped(record, now):
    """True when the two clocks disagree about the time since ``record`` (same boot only)."""
    mono = now.mono - record['mono']
    return mono < 0 or abs((now.wall - record['wall']) - mono) > STEP_LIMIT


# --- the config ------------------------------------------------------------------------------------------------

def check_config(config, path, exact_target, target_rule):
    """Refuse a ``coordinators`` map this program cannot serve safely. ``exact_target`` is the supervisor's own
    target rule (kittrial-5bb.755); there is no second one. No sentence repeats the operator's text."""
    entries, files = config.get('coordinators'), config.get('coordinator_files')
    if not isinstance(entries, dict) or not entries:
        raise ConfigError('coordinators must be a map with at least one entry')
    if len(entries) > MAX_ENTRIES:
        raise ConfigError('there are more than %d coordinators' % MAX_ENTRIES)
    if not isinstance(files, dict) or set(files) != {'lock', 'state', 'status'}:
        raise ConfigError('coordinator_files needs lock, state and status')
    lanes = config.get('lanes') or {}
    targets = [setting['target'] for setting in lanes.values()]
    if len(set(targets)) != len(targets):
        raise ConfigError('two lanes name the same target')
    for name, one in files.items():
        if not trusted_files.usable_path(one):
            raise ConfigError('coordinator_files: %s must be a plain absolute path' % name)
    for number, (label, entry) in enumerate(entries.items(), 1):
        def refuse(why):
            raise ConfigError('coordinator %d %s' % (number, why))
        if not LABEL.fullmatch(label):
            refuse('needs a label of 1 to 64 letters, digits, _, . or -')
        if label in lanes:
            refuse('has the label of a lane')
        kind = entry.get('kind') if isinstance(entry, dict) else None
        if kind == 'desktop':
            continue
        if kind != 'tmux':
            refuse('needs the kind tmux or desktop')
        if not exact_target(entry.get('target')):
            refuse('has a target that is not usable: ' + target_rule)
        if entry['target'] in targets:
            refuse('names a target that another entry names')
        targets.append(entry['target'])
        if not isinstance(entry.get('harness'), str) or not HARNESS.fullmatch(entry['harness']):
            refuse('needs a harness of 1 to 64 letters, digits, _, . or -')
        if 'intake_log' not in entry or not ('snooze_file' in entry or 'due_file' in entry):
            refuse('needs intake_log, and snooze_file or due_file')
        for role in ('snooze_file', 'due_file', 'intake_log'):
            if role in entry and not trusted_files.usable_path(entry[role]):
                refuse('has a %s that is not a plain absolute path' % role)
    try:
        trusted_files.refuse_aliases(role_paths(config, path), written_paths(config))
    except Unsafe as unsafe:
        raise ConfigError('two file roles are one file' if str(unsafe) == 'alias'
                          else 'the lock, state or status file is not one to trust (%s)' % unsafe)


def tmux_entries(config):
    return {label: entry for label, entry in config['coordinators'].items() if entry['kind'] == 'tmux'}


def written_paths(config):
    return [config['coordinator_files'][name] for name in ('lock', 'state', 'status')]


def role_paths(config, path):
    """Every role's path, the config's own included."""
    return [os.path.abspath(str(path))] + written_paths(config) + [
        entry[role] for entry in tmux_entries(config).values()
        for role in ('snooze_file', 'due_file', 'intake_log') if role in entry]


# --- the sources and the intake log ----------------------------------------------------------------------------

Event = namedtuple('Event', 'source task until instant')
#: ``readable`` False: nothing is known about the file, and nothing may be concluded from what is not in ``events``.
Source = namedtuple('Source', 'readable events bad')
#: ``kind``: ``at`` (there is a last intake, ``at``), ``none``, ``missing`` or ``unreadable`` (``why``).
Intake = namedtuple('Intake', 'kind at why bad future unterminated')


def strict_json(data):
    """The value of strict UTF-8 JSON; ``ValueError`` for anything else, NaN and too deep nesting included."""
    def refuse(word):
        raise ValueError(word)
    try:
        return json.loads(data.decode('utf-8'), parse_constant=refuse)
    except RecursionError:
        raise ValueError('nesting')


def read_source(name, path):
    """``Source`` of one dated file ``{task: {reason, until, set}}``. A bad item never drops its siblings."""
    try:
        items = strict_json(trusted_files.read_private(path, SOURCE_LIMIT))
    except (Missing, Unsafe, ValueError):
        return Source(False, [], 0)
    if not isinstance(items, dict):
        return Source(False, [], 0)
    events, bad = [], 0
    for task, item in items.items():
        instant = parse_time(item.get('until')) if isinstance(item, dict) else None
        if instant is None or len(task) > TASK_LIMIT:
            bad += 1
        else:
            events.append(Event(name, task, instant.isoformat(), instant))
    return Source(True, events, bad)


def read_tail(path):
    """The whole lines at the end of the log as ``(lines, unfinished)``; a last line with no end is not a line."""
    fd, _ = trusted_files.open_file(path)
    try:
        offset = max(0, os.fstat(fd).st_size - SOURCE_LIMIT)
        os.lseek(fd, offset, os.SEEK_SET)
        data = trusted_files.read_all(fd, SOURCE_LIMIT)
        if offset:
            before = os.pread(fd, 1, offset - 1)
            if len(before) != 1:
                raise Unsafe('read')
            if before != b'\n':
                data = data.partition(b'\n')[2]
    except OSError:
        raise Unsafe('read')
    finally:
        os.close(fd)
    try:
        lines = data.decode('utf-8').split('\n')
    except UnicodeDecodeError:
        raise Unsafe('encoding')
    return lines[:-1], lines[-1]


def read_intake(path, wall):
    """The last intake in FILE ORDER (Q14). A record more than 300 s ahead of ``wall`` is counted, never used."""
    try:
        lines, unfinished = read_tail(path)
    except Missing:
        return Intake('missing', None, None, 0, 0, False)
    except Unsafe as unsafe:
        return Intake('unreadable', None, str(unsafe), 0, 0, False)
    last, bad, future = None, 0, 0
    ahead = utc(wall) + timedelta(seconds=FUTURE_LIMIT)
    for line in lines:
        token, _, rest = line.partition(' ')
        if not re.match(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', token):
            continue
        at = parse_time(token)
        if at is None or (rest.startswith('INTAKE') and rest[6:7] not in ('', ' ', '\t')):
            bad += 1
        elif rest.startswith('INTAKE'):
            if at > ahead:
                future += 1
            else:
                last = at
    return Intake('at' if last else 'none', last, None, bad, future, bool(unfinished))


# --- the decision ----------------------------------------------------------------------------------------------

Decision = namedtuple('Decision', 'fire why pending')


def cooldown_state(record, now):
    """``none``, ``over``, ``running``, or ``recover``: the hour cannot be measured, so it starts again from now."""
    if record is None:
        return 'none'
    if not same_boot(record, now) or stepped(record, now):
        return 'recover'
    return 'over' if now.mono - record['mono'] >= HOUR else 'running'


def pending_events(sources, covered, intake, wall):
    """What has passed, has had no intake since, and was in no confirmed nudge."""
    now, found = utc(wall), []
    for source in sources.values():
        for event in source.events:
            if event.instant <= now and not (intake.kind == 'at' and intake.at >= event.instant) \
                    and [event.task, event.until] not in covered.get(event.source, []):
                found.append(event)
    return found


def item_key(event):
    """A short name of one item at one time, for the marks in the state."""
    return '%s:%s' % (event.source, hashlib.sha256(json.dumps([event.task, event.until]).encode()).hexdigest()[:16])


def decide(binding_state, sources, intake, cooldown, hold, now):
    """Whether to nudge. Pure. ``binding_state``: ``{'result', 'covered'}``; ``cooldown``: ``cooldown_state``'s word;
    ``hold``: True while a clock hold runs. ``missing``, ``unreadable`` and ``none`` leave the intake gate open."""
    pending = pending_events(sources, binding_state['covered'], intake, now.wall)
    if not pending:
        return Decision(False, 'not-pending', pending)
    if intake.kind == 'at' and not utc(now.wall) - intake.at > timedelta(seconds=HOUR):
        return Decision(False, 'intake-recent', pending)
    if hold:
        return Decision(False, 'clock-hold', pending)
    if cooldown not in ('none', 'over'):
        return Decision(False, 'cooldown', pending)
    if binding_state['result'] != 'up':
        return Decision(False, 'not-up', pending)
    return Decision(True, 'fire', pending)


# --- the state file --------------------------------------------------------------------------------------------

#: The order is the order of caution: of two phases that may be on disk, the later one is believed.
PHASES = ('text-intent', 'refused-before-send', 'done', 'text-sent', 'text-ambiguous', 'enter-intent', 'enter-sent',
          'enter-ambiguous')
SETTLED = {'text-intent': 'possible-send', 'text-ambiguous': 'possible-send', 'text-sent': 'NOT-SUBMITTED interrupted',
           'enter-intent': 'submit-unknown', 'enter-sent': 'submit-unknown', 'enter-ambiguous': 'submit-unknown'}
DOWN = ('no-pane', 'identity-changed', 'no-process')
FRESH = {'binding': None, 'latch': None, 'covered': {}, 'cooldown': None, 'attempt': None, 'episode': None,
         'unsettled_count': 0, 'report_marks': {}}


def empty_state():
    return {'version': 1, 'last_tick': None, 'hold': None, 'labels': {}}


def _number(value):
    """A time that every sum and date below can take: 0 to the year 5138, never NaN."""
    return type(value) in (int, float) and 0 <= value < 1e11


def _anchor(value, *more):
    return isinstance(value, dict) and set(value) == {'wall', 'mono', 'boot_id'} | set(more) \
        and _number(value['wall']) and _number(value['mono']) \
        and (value['boot_id'] is None or isinstance(value['boot_id'], str)) \
        and all(isinstance(value[name], str) for name in more)


def _cooldown(value):
    return value is None or _anchor(value, 'attempt') or _anchor(value, 'reason')


def _pairs(value, width):
    return isinstance(value, list) and all(
        isinstance(row, list) and len(row) == width and all(isinstance(part, str) for part in row) for row in value)


def _attempt(value):
    return value is None or (
        isinstance(value, dict) and set(value) == {'id', 'phase', 'events', 'at', 'prev_cooldown', 'outcome', 'said', 'busy'}
        and isinstance(value['id'], str) and value['phase'] in PHASES and _pairs(value['events'], 3)
        and _number(value['at']) and _cooldown(value['prev_cooldown']) and type(value['said']) is bool and type(value['busy']) is bool
        and (value['outcome'] is None or isinstance(value['outcome'], str)))


def usable_binding(value):
    """Every field is checked again here, right where it would go into a tmux format."""
    return isinstance(value, dict) and set(value) == {'server_pid', 'pane_id', 'pane_pid', 'harness'} \
        and all(isinstance(part, str) for part in value.values()) \
        and re.fullmatch(r'[0-9]{1,10}', value['server_pid']) is not None \
        and re.fullmatch(r'[0-9]{1,10}', value['pane_pid']) is not None \
        and re.fullmatch(r'%[0-9]{1,10}', value['pane_id']) is not None \
        and HARNESS.fullmatch(value['harness']) is not None


def _entry(value):
    return isinstance(value, dict) and set(value) == set(FRESH) \
        and (value['binding'] is None or usable_binding(value['binding'])) \
        and value['latch'] in (None, 'identity-changed', 'no-pane') \
        and isinstance(value['covered'], dict) and set(value['covered']) <= set(SOURCES) \
        and all(_pairs(rows, 2) for rows in value['covered'].values()) \
        and _cooldown(value['cooldown']) and _attempt(value['attempt']) \
        and (value['episode'] is None or (
            isinstance(value['episode'], dict)
            and set(value['episode']) == {'kind', 'reason', 'since_wall', 'last_alert'}
            and value['episode']['kind'] == 'down' and value['episode']['reason'] in DOWN
            and _number(value['episode']['since_wall'])
            and _anchor(value['episode']['last_alert']))) \
        and type(value['unsettled_count']) is int and value['unsettled_count'] >= 0 \
        and isinstance(value['report_marks'], dict) and all(_anchor(mark) for mark in value['report_marks'].values())


def valid_state(value):
    return isinstance(value, dict) and set(value) == {'version', 'last_tick', 'hold', 'labels'} \
        and type(value['version']) is int and value['version'] == 1 \
        and (value['last_tick'] is None or _anchor(value['last_tick'])) \
        and (value['hold'] is None or _anchor(value['hold'], 'reason')) \
        and isinstance(value['labels'], dict) \
        and all(LABEL.fullmatch(label) and _entry(entry) for label, entry in value['labels'].items())


def state_bytes(state):
    data = (json.dumps(state, sort_keys=True) + '\n').encode('ascii')
    try:
        good = len(data) <= STATE_LIMIT and valid_state(strict_json(data))
    except ValueError:
        good = False
    if not good:
        raise WriteFailed('invalid')
    return data


def read_state(path):
    """``(state, its bytes)``. Missing or invalid raises: lost state is never taken for first use."""
    data = trusted_files.read_private(path, STATE_LIMIT, single=True)
    try:
        state = strict_json(data)
    except ValueError:
        raise Unsafe('invalid')
    if not valid_state(state):
        raise Unsafe('invalid')
    return state, data


# --- what tmux answers -----------------------------------------------------------------------------------------

#: An adapter's answer about one pane. ``kind``: ``unchecked`` (nothing was learned), ``no-server``, ``absent``
#: (confirmed; ``server_pid`` is the server that said so, or ``None``) or ``found``.
Look = namedtuple('Look', 'kind server_pid pane_id pane_pid dead command')
Look.__new__.__defaults__ = (None,) * 5
#: An adapter's one observation, as tmux printed it: the client list, the identity before and after, two captures.
Shot = namedtuple('Shot', 'clients before styled plain after')
#: What ``Shot.before`` and ``after`` hold, in this order; the command is last because it can be any text. ``blocked`` is
#: the supervisor's own rule (kittrial-5bb.755): copy or scroll mode, dead, input off, or synchronized with others.
SHOT_FIELDS = ('server_pid', 'pane_id', 'pane_pid', 'blocked', 'dead', 'width', 'command')
TYPED, REFUSED, AMBIGUOUS = 'typed', 'refused', 'ambiguous'


def judge_bound(look, binding):
    """``(result, reason)`` of a bound entry (plan 3.7): the server's pid comes before everything else."""
    if look.kind == 'unchecked':
        return 'unchecked', None
    if look.kind == 'no-server':
        return 'down', 'identity-changed'
    if look.server_pid != binding['server_pid']:
        return 'down', 'identity-changed'
    if look.kind == 'absent':
        return 'down', 'no-pane'
    if look.pane_id != binding['pane_id'] or look.pane_pid != binding['pane_pid'] or look.dead:
        return 'down', 'identity-changed'
    return ('up', None) if look.command == binding['harness'] else ('unsettled', None)


def judge_unbound(look, harness):
    """The same for an entry with no binding; ``enroll`` when its pane shows the harness."""
    if look.kind == 'unchecked':
        return 'unchecked', None
    if look.kind in ('no-server', 'absent'):
        return 'down', 'no-pane'
    if look.dead:
        return 'down', 'no-process'
    return ('enroll', None) if look.command == harness else ('unsettled', None)


def judge_shot(shot, binding, wall, width):
    """Why an observation proves nothing, or ``None`` when it is good: the pane is the bound one before and after,
    takes keys, is wide enough, and no attached person has been active in the last ten seconds."""
    if shot is None:
        return 'pane-unreadable'
    want = [binding['server_pid'], binding['pane_id'], binding['pane_pid']]
    fields = shot.before.split('|', len(SHOT_FIELDS) - 1)
    if shot.before != shot.after or len(fields) != len(SHOT_FIELDS):
        return 'identity-changed'
    if fields[:3] != want or fields[4] != '0' or fields[6] != binding['harness']:
        return 'identity-changed'
    if fields[3] != '0':
        return 'blocked'
    if not re.fullmatch('[0-9]{1,6}', fields[5]) or int(fields[5]) < width:
        return 'narrow-pane'
    for client in shot.clients.splitlines():
        if not re.fullmatch('[0-9]{1,12}', client):
            return 'human-unknown'
    if any(int(client) >= int(wall) - HUMAN_QUIET for client in shot.clients.splitlines()):
        return 'human-active'
    return None


# --- the box ---------------------------------------------------------------------------------------------------

def box_lines(plain, rows):
    """The exact content rows of the box in the PLAIN capture (RULING C1), or ``None`` when its rules are not where
    the classifier saw them. Only the side border and the spaces at the end of a row are removed."""
    lines = plain.split('\n')
    top, bottom = rows
    if bottom >= len(lines) or not pane_classifier.is_rule(lines[top]) or not pane_classifier.is_rule(lines[bottom]):
        return None
    found = []
    for line in lines[top + 1:bottom]:
        line = line.rstrip(' ')
        # A border is a border only on both sides: one "|" at the end of a row is something a person typed.
        if len(line) > 1 and line[0] in pane_classifier.BORDERS and line[-1] in pane_classifier.BORDERS:
            line = line[1:-1].rstrip(' ')
        found.append(line)
    return found


def prompt_separator(plain, rows):
    """The one character after the prompt glyph as this box draws it: a space or a no-break space (2.1.357 draws the
    latter). Anything else, or nothing, is ``None``: a box this program does not know (amendment K1)."""
    found = plain.split('\n')[rows[0] + 1].partition(pane_classifier.PROMPT_GLYPH)[2][:1]
    return found if found in (' ', '\u00a0') else None


def expected_lines(empty, separator, text):
    """The box rows after ``text`` is typed into the box that showed ``empty``: the prompt glyph, the box's own
    separator, the text. A grey suggestion in ``empty`` goes away with the first key, so of the other rows only the
    blank ones stay."""
    before, glyph, _ = empty[0].partition(pane_classifier.PROMPT_GLYPH) if empty else ('', '', '')
    if not glyph or not separator:
        return None
    return [before + glyph + separator + text] + [row for row in empty[1:] if not row.strip()]


#: What a harness may draw before a line of the transcript (RULING C2).
MARGIN = '\u2502\u2503\u2551|>\u276f\u203a\u2022\u25cf\u23fa'


def normalized(line):
    line = pane_classifier.strip_sgr(line)
    while line and (line[0].isspace() or line[0] in MARGIN):
        line = line[1:]
    return ' '.join(line.split())


def count_submitted(styled, top, text):
    """How many transcript lines above the box are ``text``, normalized (RULING C2)."""
    want = normalized(text)
    return sum(normalized(line) == want for line in styled.split('\n')[:top])


# --- report lines ----------------------------------------------------------------------------------------------

def report_title(items):
    return 'Coordinators: %d item%s' % (items, '' if items == 1 else 's')


def report_line(wall, prefix, label, message, items=1):
    """One line in lanesup's own shape (Q8, revised Q13). ``ok`` and ``detail`` are about the delivery of the line
    itself; whether it is an alert is in the prefix of the message only."""
    return json.dumps({'at': stamp(wall), 'detail': 'no sender configured: logged only', 'dry_run': False,
                       'items': items, 'message': '%s %s: %s' % (prefix, label, message), 'ok': True, 'priority': 0,
                       'title': report_title(items)}, sort_keys=True)


#: What a refused observation is called in a report. Those in ``HOLDS`` are said only when they last.
PANE_REPORTS = {'dialog': 'BLOCKED-ON-DIALOG', 'input-typed': 'INPUT-HELD', 'unknown': 'classifier-unknown',
                'human-unknown': 'human-unknown', 'pane-unreadable': 'pane-unreadable'}
#: Nothing may be typed now, and no other report says so (K7). ``guard``: tmux itself refused the text, because the pane
#: was not the bound one, or not ready, at that moment. ``box-changed``: two looks at the box did not agree.
#: ``identity-changed``: a look right before the text did not show the bound pane, though this tick had found it up.
HOLDS = ('busy', 'blocked', 'narrow-pane', 'human-active', 'guard', 'box-changed', 'identity-changed')
#: Holds are timed for this many items of one coordinator, the oldest ones, so that the state stays small.
HELD_ITEMS = 20
#: One look at the pane during a nudge: ``reason`` (it proves nothing), or the state, the box rows, the count of the
#: line in the transcript, and the separator after the prompt glyph.
Seen = namedtuple('Seen', 'reason state rows count separator')


class Watch:
    """The coordinators of one config. ``terminals``: an adapter per tmux coordinator; ``lanes``: per lane;
    ``clock``: the wall clock, always the caller's."""

    def __init__(self, config, path, terminals, clock, lanes=None, log=None, mono=time.monotonic, boot_id=read_boot_id,
                 sleep=time.sleep, holder=None):
        self.config, self.path, self.terminals, self.lanes = config, path, terminals, lanes or {}
        self.entries, files = tmux_entries(config), config['coordinator_files']
        self.lock_path, self.state_path, self.status_path = files['lock'], files['state'], files['status']
        self.log = log or (lambda line: print(line, flush=True))
        self.clock, self.mono, self.boot_id, self.sleep = clock, mono, boot_id, sleep
        self.holder = holder or 'nudge-supervisor:%d' % os.getpid()
        self.text = nudge_messages.COORDINATOR_TEXTS['intake']
        self.width = len(self.text) + 8
        self.report_write_failures = 0
        #: No key for anyone until a whole state write has succeeded again (plan 3.5, "Inhibit").
        self.inhibited = False
        #: The state before a write whose rename happened but whose directory fsync failed.
        self.doubt = None
        #: Marks of the reports that cannot depend on the state file.
        self.loose = {}
        self.last = {}
        self.lease = self.state = self.saved = None
        self.identities = {}

    def now(self):
        return Now(self.clock(), self.mono(), self.boot_id())

    # Reports.

    def say(self, prefix, label, message):
        try:
            self.log(report_line(self.clock(), prefix, label, message))
        except Exception:
            self.report_write_failures += 1

    def _due(self, marks, key):
        """True when a standing condition is to be said: the first time, then every six hours of one boot."""
        now, mark = self.now(), marks.get(key)
        if mark is not None and not same_boot(mark, now):
            marks[key] = anchor(now)
            return False
        if mark is not None and 0 <= now.mono - mark['mono'] < REMIND:
            return False
        marks[key] = anchor(now)
        return True

    def _standing(self, label, group, code, message=None, prefix='!'):
        self.seen.add((label, group + ':' + code))
        if self._due(self._of(label)['report_marks'], group + ':' + code):
            self.say(prefix, label, message or code)

    def _judged(self, label, group):
        """The group was looked at in full: a condition of it that was not seen now is over."""
        marks = self._of(label)['report_marks']
        for key in [key for key in marks if key.startswith(group + ':') and (label, key) not in self.seen]:
            del marks[key]

    def _loose(self, label, code, message=None):
        if self._due(self.loose, (label, code)):
            self.say('!', label, message or code)

    def _everyone(self, code, message=None):
        for label in self.entries:
            self._loose(label, code, message)

    def _over(self, code, label=None):
        for key in [key for key in self.loose if key[1] == code and label in (None, key[0])]:
            del self.loose[key]

    # The lock and the state.

    def _of(self, label):
        return self.state['labels'].setdefault(label, copy.deepcopy(FRESH))

    def _take(self):
        """A lease or ``Busy``. Aliases are refused before anything is written, the holder's name included."""
        self.identities = trusted_files.refuse_aliases(role_paths(self.config, self.path), written_paths(self.config))
        taken = send_lock.acquire(self.lock_path, self.holder)
        if not isinstance(taken, send_lock.Busy):
            self.identities[self.lock_path] = taken.key
            self.lease = taken
        return taken

    def _let_go(self):
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()

    def _write(self, path, data):
        # Every file this program writes goes through here. Without the lock someone else may write them by now, and what
        # they wrote must not be undone.
        if not self.lease.valid():
            raise WriteFailed('lease-lost')
        trusted_files.write_atomic(path, data, {key for other, key in self.identities.items() if other != path},
                                   allowed=self.lease.valid)
        found = trusted_files.identity(path)
        if found is not None:
            self.identities[path] = found.key

    def _load(self):
        self.state, self.saved = read_state(self.state_path)

    def _save(self):
        """Put the whole state on disk. False: it may not be there, and no key is sent by anyone from now on."""
        try:
            data = state_bytes(self.state)
            self._write(self.state_path, data)
        except (WriteFailed, Missing, Unsafe, OSError) as error:
            if getattr(error, 'renamed', False) and self.doubt is None:
                self.doubt = json.loads(self.saved.decode('ascii'))
            self.inhibited = self.broken = True
            self._everyone('state-write-failed')
            return False
        self.saved, self.doubt, self.inhibited = data, None, False
        self._over('state-write-failed')
        for key in [key for key in self.loose if key[1].startswith('attempt:')]:
            del self.loose[key]  # the attempt's own mark is on disk now
        return True

    def init_state(self):
        """Create the empty state file, once. Raises ``Unsafe`` when it exists or cannot be created."""
        taken = self._take()
        if isinstance(taken, send_lock.Busy):
            raise Unsafe('lock-busy')
        try:
            if trusted_files.identity(self.state_path) is not None:
                raise Unsafe('exists')
            try:
                self._write(self.state_path, state_bytes(empty_state()))
            except WriteFailed:
                raise Unsafe('state-write-failed')
        finally:
            self._let_go()

    def enroll(self, label):
        """Forget the pane ``label`` was bound to; the next tick binds the one its target then names."""
        if label not in self.entries:
            raise Unsafe('no-such-coordinator')
        taken = self._take()
        if isinstance(taken, send_lock.Busy):
            raise Unsafe('lock-busy')
        try:
            try:
                self._load()
            except Missing:
                raise Unsafe('state-unreadable')
            self._of(label).update(binding=None, latch=None, attempt=None, unsettled_count=0)
            if not self._save():
                raise Unsafe('state-write-failed')
        finally:
            self._let_go()

    # One pass.

    def tick(self):
        """Look at every coordinator once; nudge at most one."""
        self.seen, self.results, self.counts, self.unfit, self.broken = set(), {}, {}, {}, False
        try:
            taken = self._take()
        except (Unsafe, Missing, OSError):
            # The files cannot be told apart or trusted, so none is written, the status file included.
            self._everyone('state-unreadable')
            return
        if isinstance(taken, send_lock.Busy):
            self._everyone('lock-busy', 'lock-busy holder=%s' % (taken.holder or 'unknown'))
            return
        self._over('lock-busy')
        try:
            try:
                self._load()
            except (Missing, Unsafe):
                self._everyone('state-unreadable')
                self.results = {label: ('unchecked', 'state-unreadable') for label in self.entries}
                self.state = empty_state()
            else:
                self._over('state-unreadable')
                self._pass()
            self._write_status()
        finally:
            self._let_go()

    def _pass(self):
        quiet = self.inhibited
        self._believe_the_worse()
        hold = self._clocks(self.now())
        if self._settle() or quiet:
            # What was found on disk is written down as settled before anything else; no new decision this tick.
            quiet = True
            if not self._save():
                self._say_who_is_gone()
                return
        self._observe()
        for label, decision in self._decisions(hold):
            if decision.fire and not quiet:
                # One attempt per tick; the next label waits for the next one. A refusal before any key is no attempt.
                quiet = self._nudge(label, decision.pending)
                if self.broken:
                    return
                self._report_held(label, decision.pending)
        self.state['last_tick'] = anchor(self.now())
        if self._save():
            self._over('clock-stepped')

    def _believe_the_worse(self):
        """After a failed directory fsync either state may be the one that lasts: take the more cautious attempt."""
        for label, old in (self.doubt or {'labels': {}})['labels'].items():
            entry = self._of(label)
            before, after = old['attempt'], entry['attempt']
            if before and after and before['id'] == after['id'] \
                    and PHASES.index(before['phase']) > PHASES.index(after['phase']):
                entry.update(attempt=before, covered=old['covered'])

    def _clocks(self, now):
        """True while a clock hold runs. A wall step since the last tick starts one (plan 3.4)."""
        last, hold = self.state['last_tick'], self.state['hold']
        if last is not None and now.boot is not None and same_boot(last, now) and stepped(last, now):
            hold = anchor(now, reason='clock-stepped')
            self._everyone('clock-stepped')
        elif hold is not None and (not same_boot(hold, now) or now.mono < hold['mono']):
            hold = anchor(now, reason=hold['reason'])
        elif hold is not None and now.mono - hold['mono'] >= HOUR:
            hold = None
        self.state['hold'] = hold
        return hold is not None

    def _tell(self, label, outcome, prefix='!'):
        """Say what became of the attempt, then mark it. The mark goes to disk with the next write of the state, so a
        watch that dies in between leaves the line to the next one: twice is better than never. While that write fails,
        this process says it again only after six hours."""
        attempt = self._of(label)['attempt']
        if not attempt['said'] and self._due(self.loose, (label, 'attempt:%s %s' % (attempt['id'], outcome))):
            self.say(prefix, label, outcome)
        attempt['said'] = True

    def _settle(self):
        """Close every attempt that a dead holder, or a failed write, left open, and say each outcome that nobody has
        said yet. Never a key, never a new anchor."""
        settled = False
        for label in self.entries:
            attempt = self._of(label)['attempt']
            if attempt is not None and (attempt['phase'] in SETTLED or attempt['phase'] == 'done' and not attempt['said']):
                outcome = SETTLED.get(attempt['phase'], attempt['outcome'])
                self._tell(label, outcome, '-' if outcome == 'nudge submitted' else '!')
                attempt.update(phase='done', outcome=outcome, events=[])
                self.last[label] = outcome
                settled = True
        return settled

    # What is there.

    def _panes(self, skip=None):
        """``(panes, unreadable)``: who stands on which ``(server pid, pane id)``, from fresh lookups, and whether
        any entry could not be resolved, so that nobody can be shown to be alone on a pane."""
        panes, unreadable = {}, False
        for label in self.entries:
            binding = self._of(label)['binding']
            if binding is not None:
                panes.setdefault((binding['server_pid'], binding['pane_id']), []).append(label)
                continue
            look = self.looks.get(label) or self.terminals[label].resolve()
            unreadable = unreadable or look.kind == 'unchecked'
            if look.kind == 'found':
                panes.setdefault((look.server_pid, look.pane_id), []).append(label)
        for lane, terminal in self.lanes.items():
            if lane == skip:
                continue
            look = terminal.resolve()
            unreadable = unreadable or look.kind == 'unchecked'
            if look.kind == 'found':
                panes.setdefault((look.server_pid, look.pane_id), []).append(lane)
        return panes, unreadable

    def _observe(self):
        self.looks, judged = {}, {}
        for label, setting in self.entries.items():
            entry, terminal = self._of(label), self.terminals[label]
            if entry['binding'] is None:
                self.looks[label] = terminal.resolve()
                judged[label] = judge_unbound(self.looks[label], setting['harness'])
            elif entry['latch'] is not None:
                # A pane that is gone, or was replaced, does not come back on its own: only --enroll clears this.
                judged[label] = 'down', entry['latch']
            elif entry['binding']['harness'] != setting['harness']:
                judged[label] = 'down', 'identity-changed'
            else:
                judged[label] = judge_bound(terminal.look(entry['binding']), entry['binding'])
        panes, unreadable = self._panes()
        shared = {name for names in panes.values() if len(names) > 1 for name in names}
        for label, (result, reason) in judged.items():
            entry = self._of(label)
            self._unanswered(label, result)
            if label in shared:
                self.unfit[label] = 'duplicate-pane'
                self._standing(label, 'twin', 'duplicate-pane')
            elif unreadable:
                self.unfit[label] = 'pane-unreadable'
                if result == 'up':
                    self._standing(label, 'twin', 'pane-unreadable')
            self._judged(label, 'twin')
            if result == 'enroll':
                if label in shared:
                    self.results[label] = 'unbound', 'duplicate-pane'
                    continue
                self._bind(label, self.looks[label])
                self.unfit.setdefault(label, 'enrolled')
                result = 'up'
            self.results[label] = self._episode(label, result, reason)
            if result == 'down' and entry['binding'] is not None and reason != 'no-process':
                entry['latch'] = reason

    def _say_who_is_gone(self):
        """While no state can be written there are no episodes either, but a pane that is gone is still said."""
        for label, setting in self.entries.items():
            binding, terminal = self._of(label)['binding'], self.terminals[label]
            result, reason = judge_bound(terminal.look(binding), binding) if binding \
                else judge_unbound(terminal.resolve(), setting['harness'])
            self.results[label] = result if result != 'enroll' else 'unbound', reason
            if result == 'down' and self._of(label)['episode'] is None:
                self._loose(label, 'down', 'down (%s) since %s' % (reason, stamp(self.clock())))
            elif result == 'up':
                self._over('down', label)

    def _unanswered(self, label, result):
        """Unreadable is not down. But from the second tick in a row it is said, or nobody would know that nothing is
        watched. The first one leaves only a mark, in the state, so that this also counts across restarts."""
        marks = self._of(label)['report_marks']
        if result != 'unchecked':
            marks.pop('look:first', None)
        elif 'look:first' in marks:
            self._standing(label, 'look', 'pane-unreadable')
        else:
            marks['look:first'] = anchor(self.now())
            return
        self.seen.add((label, 'look:first'))
        self._judged(label, 'look')

    def _bind(self, label, look):
        self._of(label).update(latch=None, unsettled_count=0, binding={
            'server_pid': look.server_pid, 'pane_id': look.pane_id, 'pane_pid': look.pane_pid,
            'harness': self.entries[label]['harness']})
        self.say('-', label, 'enrolled')

    def _episode(self, label, result, reason):
        """Say down once per episode and every six hours, and up only on a positive look at the enrolled pane."""
        entry = self._of(label)
        if result == 'unsettled':
            entry['unsettled_count'] += 1
            if entry['unsettled_count'] >= 2:
                result, reason = 'down', 'no-process'
        if result == 'up':
            entry['unsettled_count'] = 0
            if entry['episode'] is not None:
                entry['episode'] = None
                self.say('-', label, 'up')
        elif result == 'down':
            episode = entry['episode']
            marks = {} if episode is None or episode['reason'] != reason else {'down': episode['last_alert']}
            since = episode['since_wall'] if marks else self.clock()
            if self._due(marks, 'down'):
                self.say('!', label, 'down (%s) since %s' % (reason, stamp(since)))
            entry['episode'] = {'kind': 'down', 'reason': reason, 'since_wall': since, 'last_alert': marks['down']}
        return result, reason

    # What is due.

    def _decisions(self, hold):
        """``(label, Decision)`` for each coordinator, from files read now, under the lock."""
        found = []
        for label, setting in self.entries.items():
            entry, now = self._of(label), self.now()
            sources = {name: read_source(name, setting[name + '_file']) for name in SOURCES if name + '_file' in setting}
            intake = read_intake(setting['intake_log'], now.wall)
            bad = sum(source.bad for source in sources.values())
            for name, source in sources.items():
                if not source.readable:
                    self._standing(label, 'files', name + '-file-unreadable')
                elif name in entry['covered']:
                    # Only a clean read shows that an item is gone from the file.
                    keys = [[event.task, event.until] for event in source.events]
                    entry['covered'][name] = [key for key in entry['covered'][name] if key in keys]
            if bad:
                self._standing(label, 'files', 'items-unreadable', 'items-unreadable n=%d' % bad)
            self._report_intake(label, intake)
            self._judged(label, 'files')
            cooldown = cooldown_state(entry['cooldown'], now)
            if cooldown == 'recover':
                entry['cooldown'] = anchor(now, reason='recovered')
                self._standing(label, 'clock', 'cooldown-recovered')
            self._judged(label, 'clock')
            result = self.results[label][0] if label not in self.unfit and entry['binding'] is not None else 'unfit'
            decision = decide({'result': result, 'covered': entry['covered']}, sources, intake, cooldown, hold, now)
            self.counts[label] = len(decision.pending), bad
            if not decision.pending:
                self._judged(label, 'pane')  # nothing is held up any more: the next time is a new episode
            self._forget_held(entry['report_marks'], sources, {item_key(event) for event in decision.pending})
            found.append((label, decision))
        return found

    def _report_intake(self, label, intake):
        if intake.kind == 'missing':
            self._standing(label, 'files', 'intake-missing', 'intake-unchecked missing')
        elif intake.kind == 'unreadable':
            self._standing(label, 'files', 'intake-unreadable', 'intake-unchecked unreadable:%s' % intake.why)
        elif intake.kind == 'none':
            self._standing(label, 'files', 'intake-none', prefix='-')
        if intake.bad:
            self._standing(label, 'files', 'intake-bad', 'intake-bad n=%d' % intake.bad)
        if intake.unterminated:
            self._standing(label, 'files', 'intake-unterminated')
        if intake.future:
            self._standing(label, 'files', 'intake-future', 'intake-future n=%d' % intake.future)

    # One nudge (plan 3.5). The numbers are the steps of its table.

    def _see(self, label, deadline):
        """L, then O: the lease, then one observation of the bound pane, judged."""
        def no(reason):
            return Seen(reason, None, None, 0, None)
        if not self.lease.valid():
            return no('lease-lost')
        left = deadline - self.mono()
        if left < MIN_BUDGET:
            return no('pane-unreadable')
        binding, wall = self._of(label)['binding'], self.clock()
        shot = self.terminals[label].observe(binding, min(CALL_LIMIT, left))
        reason = judge_shot(shot, binding, wall, self.width)
        if reason is not None:
            return no(reason)
        found = pane_classifier.classify(shot.styled, binding['harness'])
        if found.box_rows is None:
            return Seen(None, found.state, None, 0, None)
        rows = box_lines(shot.plain, found.box_rows)
        if rows is None:
            return no('box-changed')
        return Seen(None, found.state, rows, count_submitted(shot.styled, found.box_rows[0], self.text),
                    prompt_separator(shot.plain, found.box_rows))

    def _phase(self, label, phase, **more):
        self._of(label)['attempt'].update(phase=phase, **more)
        return self._save()

    def _end(self, label, outcome, prefix='!'):
        """Close the attempt with what became of it, not yet said; then say so. The last write of the tick stores that it
        was said. When the first write fails, the next tick settles what the disk holds and says that instead."""
        self.last[label] = outcome
        if self._phase(label, 'done', outcome=outcome, events=[]):
            self._tell(label, outcome, prefix)

    def _refused_before_send(self, label, reason):
        """It is proved that no key was sent: the hour goes back to what it was."""
        entry = self._of(label)
        entry['cooldown'] = entry['attempt']['prev_cooldown']
        self.last[label] = reason
        self._phase(label, 'refused-before-send', outcome=reason, events=[])

    def _report_pane(self, label, reason):
        if reason in PANE_REPORTS:
            self._standing(label, 'pane', PANE_REPORTS[reason])
        self._judged(label, 'pane')

    def _forget_held(self, marks, sources, pending):
        """Drop the marks of the items that are no longer due. Only a clean read shows that one is gone. When none is
        left of those the message was about, the next stall is a new one."""
        for key in [key for key in marks if key.startswith(('run:', 'told:'))]:
            source = sources.get(key.split(':')[1])
            if key.split(':', 1)[1] not in pending and (source is None or source.readable):
                del marks[key]
        if not any(key.startswith('told:') for key in marks):
            marks.pop('held:nudge-held', None)

    def _report_held(self, label, events):
        """After each attempt (K7). An item's run of holds begins at its first held attempt after the last one that ended
        in any other way (``run:``). Once a run has lasted an hour it is said, and the item is marked ``told:``."""
        marks, now, outcome = self._of(label)['report_marks'], self.now(), self.last[label]
        if outcome not in HOLDS:
            over = ('run:', 'told:', 'held:') if outcome == 'nudge submitted' else ('run:',)
            for key in [key for key in marks if key.startswith(over)]:
                del marks[key]
            return
        told = []
        for event in sorted(events, key=lambda event: (event.instant, event.task))[:HELD_ITEMS]:
            key = item_key(event)
            lasted = cooldown_state(marks.get('run:' + key), now)
            if lasted in ('none', 'recover'):
                marks['run:' + key] = anchor(now)
            elif lasted == 'over':
                told.append(key)
        if told and self._due(marks, 'held:nudge-held'):
            self.say('!', label, 'nudge-held ' + outcome)
        marks.update({'told:' + key: anchor(now) for key in told})

    def _nudge(self, label, events):
        """Type the fixed line and press Enter once. True when a key was sent or may have been, or
        nothing more can be done in this tick; False when it is proved that none was: then the next coordinator has its
        turn, with a time of its own."""
        entry, terminal, deadline = self._of(label), self.terminals[label], self.mono() + SEQUENCE_BUDGET
        # 2: look, and write nothing.
        seen = self._see(label, deadline)
        free = seen.reason is None and seen.state in ('input-empty', 'input-suggestion')
        wanted = expected_lines(seen.rows, seen.separator, self.text) if free else None
        reason = None if wanted else seen.reason or ('unknown' if free else seen.state)
        self._report_pane(label, reason)
        if reason is not None:
            self.last[label] = reason
            return False
        empty, before = seen.rows, seen.count
        # 3: the intent and the hour, in one write, before any key.
        now, number = self.now(), secrets.token_hex(8)
        entry['attempt'] = {'id': number, 'phase': 'text-intent', 'at': now.wall, 'prev_cooldown': entry['cooldown'],
                            'events': [[event.source, event.task, event.until] for event in events],
                            'outcome': None, 'said': False, 'busy': False}
        entry['cooldown'] = anchor(now, attempt=number)
        if not self._save():
            return True
        # 4: look again, now that the intent is durable.
        seen = self._see(label, deadline)
        if seen.reason or seen.state not in ('input-empty', 'input-suggestion') or seen.rows != empty \
                or deadline - self.mono() < MIN_BUDGET:
            reason = seen.reason or (seen.state if seen.state not in ('input-empty', 'input-suggestion')
                                     else 'box-changed' if seen.rows != empty else 'pane-unreadable')
            self._report_pane(label, reason)
            self._refused_before_send(label, reason)
            return False
        # 5: the text.
        answer = terminal.type_text(entry['binding'], self.text, min(CALL_LIMIT, deadline - self.mono()))
        if answer == REFUSED:
            self._refused_before_send(label, 'guard')
            return False
        if answer != TYPED:
            self.last[label] = 'possible-send'
            if self._phase(label, 'text-ambiguous'):
                self._tell(label, 'possible-send')
            return True
        if not self._phase(label, 'text-sent'):
            return True
        # 6: the whole box must come to hold exactly the text.
        reason = self._verify(label, deadline, empty, wanted)
        if reason is not None:
            self._end(label, 'NOT-SUBMITTED ' + reason)
            return True
        # 7: the intent to press Enter.
        if not self._phase(label, 'enter-intent'):
            self.last[label] = 'NOT-SUBMITTED state-write-failed'
            self.say('!', label, self.last[label])
            return True
        # 8: the last look: any difference, and Enter is not pressed.
        seen = self._see(label, deadline)
        if seen.reason or seen.state != 'input-typed' or seen.rows != wanted or deadline - self.mono() < MIN_BUDGET:
            reason = seen.reason or (seen.state if seen.state in ('dialog', 'busy', 'unknown') else
                                     'box-changed' if seen.state != 'input-typed' or seen.rows != wanted
                                     else 'pane-unreadable')
            self._end(label, 'NOT-SUBMITTED ' + reason)
            return True
        # 9: Enter, once, and only while the row that was just compared is still on the screen.
        answer = terminal.press_enter(entry['binding'], wanted[0], min(CALL_LIMIT, deadline - self.mono()))
        if answer == REFUSED:
            self._end(label, 'NOT-SUBMITTED enter-refused')
            return True
        if answer != TYPED:
            self.last[label] = 'submit-unknown'
            if self._phase(label, 'enter-ambiguous'):
                self._tell(label, 'submit-unknown')
            return True
        if not self._phase(label, 'enter-sent'):
            return True
        # 10 and 11: what became of it. There is no second Enter.
        outcome, busy = self._submission(label, deadline, wanted, before)
        entry['attempt']['busy'] = busy
        if outcome != 'nudge submitted':
            self._end(label, outcome)
            return True
        for event in events:
            entry['covered'].setdefault(event.source, []).append([event.task, event.until])
        self._end(label, outcome, prefix='-')
        return True

    def _verify(self, label, deadline, empty, wanted):
        """``None`` when the box holds exactly ``wanted``, else why not. It waits while the harness still draws."""
        until = self.mono() + VERIFY_SECONDS
        while True:
            seen = self._see(label, deadline)
            if seen.reason:
                return seen.reason
            if seen.state in ('dialog', 'busy', 'unknown'):
                return seen.state
            if seen.state == 'input-typed':
                if seen.rows == wanted:
                    return None
                if not (len(seen.rows) == len(wanted) and seen.rows[1:] == wanted[1:]
                        and wanted[0].startswith(seen.rows[0])):
                    return 'box-changed'
            if self.mono() >= until:
                return 'text-not-in-box'
            self.sleep(VERIFY_EVERY)

    def _submission(self, label, deadline, wanted, before):
        """``(outcome, busy)`` after Enter (plan 3.5, step 10, amendment K2). The proof is one more copy of the line in
        the transcript, whether the harness is idle or already at work on it (``busy``)."""
        until, last, failure = self.mono() + SUBMIT_SECONDS, None, 'pane-unreadable'
        while True:
            seen = self._see(label, deadline)
            if seen.reason:
                failure = 'identity-changed' if seen.reason == 'identity-changed' else 'pane-unreadable'
            else:
                last = seen
                if seen.count > before:
                    if seen.state in ('input-empty', 'input-suggestion', 'busy'):
                        return 'nudge submitted', seen.state == 'busy'
                    if seen.state == 'input-typed' and seen.rows != wanted:
                        return 'submit-unconfirmed other-input', False
            if self.mono() >= until or deadline - self.mono() < MIN_BUDGET:
                break
            self.sleep(SUBMIT_EVERY)
        if last is None:
            return 'submit-unconfirmed ' + failure, False
        if last.state == 'input-typed':
            return 'NOT-SUBMITTED still-in-box' if last.rows == wanted else 'submit-unconfirmed other-input', False
        if last.state in ('input-empty', 'input-suggestion'):
            return 'submit-unconfirmed no-history', False
        return 'submit-unconfirmed ' + last.state, last.state == 'busy'

    # The lane path.

    def carry_lane(self, lane, shown, carry):
        """Run ``carry(terminal)`` for one lane request under the lock, on the pane that was checked, or on ``None`` when
        the lane has none: one that comes up later was checked by nobody. The answer ``None``: it was not run, nothing was typed or restarted, and the request is to be left unclaimed (plan 4.1)."""
        def leave(code, message=None):
            self._loose(shown, code, message)
        try:
            taken = self._take()
        except (Unsafe, Missing, OSError):
            return leave('state-unreadable')
        if isinstance(taken, send_lock.Busy):
            return leave('lock-busy', 'lock-busy holder=%s' % (taken.holder or 'unknown'))
        try:
            self.looks = {}
            try:
                self._load()
            except (Missing, Unsafe):
                return leave('state-unreadable')
            if self.inhibited:
                return leave('state-write-failed')
            terminal = self.lanes[lane]
            look = terminal.resolve()
            panes, unreadable = self._panes(skip=lane)
            if look.kind == 'found' and (look.server_pid, look.pane_id) in panes:
                return leave('duplicate-pane')
            if look.kind == 'unchecked' or (unreadable and look.kind == 'found'):
                return leave('pane-unreadable')
            if look.kind == 'found':
                terminal = terminal.held_as(look)
                if terminal is None:
                    return leave('pane-unreadable')
            for code in ('lock-busy', 'state-unreadable', 'state-write-failed', 'duplicate-pane', 'pane-unreadable'):
                self._over(code, shown)
            return carry(terminal if look.kind == 'found' else None)
        finally:
            self._let_go()

    # The status file.

    def _write_status(self):
        rows = {}
        for label, entry in self.config['coordinators'].items():
            if entry['kind'] == 'desktop':
                rows[label] = {'state': NOT_WATCHED}
                continue
            result, reason = self.results.get(label, ('unchecked', None))
            mine = self.state['labels'].get(label, FRESH)
            pending, bad = self.counts.get(label, (0, 0))
            rows[label] = {'state': result, 'reason': reason or self.unfit.get(label),
                           'since': stamp(mine['episode']['since_wall']) if mine['episode'] else None,
                           'last_outcome': self.last.get(label) or (mine['attempt'] or {}).get('outcome'),
                           'busy': bool((mine['attempt'] or {}).get('busy')), 'pending_events': pending, 'unreadable_items': bad}
        data = {'version': 1, 'at': stamp(self.clock()), 'report_write_failures': self.report_write_failures,
                'coordinators': rows}
        try:
            self._write(self.status_path, (json.dumps(data, sort_keys=True, indent=1) + '\n').encode('ascii'))
        except (WriteFailed, Missing, Unsafe, OSError):
            if not self.broken:  # else it has just been said
                self._everyone('status-write-failed', 'state-write-failed')
        else:
            self._over('status-write-failed')
