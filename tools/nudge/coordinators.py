"""The coordinator watch (kittrial-5bb.747; docs/NUDGE_CARRIER.md, "Coordinator watch"): a library.

It wakes a coordinator session whose own dated items have passed, and says when that session is gone. It runs
outside the session, as the same host user, and reads only the files its config names and the tmux panes it is
given: never a task, a comment or the board. What it types is one fixed line (``nudge_messages.COORDINATOR_TEXTS``),
only into an empty input box, under one lock, with its intent on disk before each key. It never presses Enter
twice and never clears a box. Its reports hold labels, closed codes, times and counts, never pane or file content.

The terminal is an adapter's (``supervisor.TmuxTerminal``); clocks, log and boot id are passed in, so tests fake them.
"""
import copy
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
