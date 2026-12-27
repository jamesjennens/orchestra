#!/usr/bin/env python3
"""Reference lane nudge supervisor (kittrial-5bb.415; docs/NUDGE_CARRIER.md).

A program to COPY and run as the lane's own user, as tools/wake/ is, not a service the kit runs. It holds
a ``nudges`` credential, polls the server for nudge requests addressed to this account's lanes, and types
the kit's fixed text (``nudge_messages.py``) into the lane's terminal, only when that terminal's foreground
process is the lane's configured harness at its own prompt. It never reads a task, a comment or the board,
and it never types anything the server sent: the server sends a key and a message-set version, the text
comes from this program's own copy. It answers each request once with a closed outcome.

The terminal is behind the ``Terminal`` interface; ``TmuxTerminal`` is the one adapter supplied.
Nothing here imports a POSIX-only module at module level.
"""
import argparse
import copy
import errno
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import nudge_messages  # noqa: E402

POLL_FLOOR = 30
#: A lane that was typed to this recently is not typed to again (the outcome is ``coalesced``).
COALESCE_SECONDS = 5 * 60
RESTART_WAIT = 60
#: The only tmux targets accepted (kittrial-5bb.755): ``=SESSION:`` or a ``%N`` pane id. A window or pane number is
#: refused: tmux 3.2a answers a missing one with another pane, and reads a number as the start of a window name.
EXACT_TARGET = re.compile(r'%[0-9]+|=[A-Za-z0-9_-]{1,64}:')
TARGET_RULE = ('the target must be exact: =SESSION: (SESSION is 1 to 64 letters, digits, _ or -, ASCII only) '
               'or a %N pane id')
#: What tmux is asked about a target before anything is done with it: the session's name and the pane's id, and
#: which tmux server answered (its pid and start time): a %N is unique only within one server's life (R755-13).
IDENTITY_FORMAT = '#{session_name} #{pane_id} #{pid} #{start_time}'
IDENTITY = re.compile(r'(.*) (%[0-9]+) ([0-9]+) ([0-9]+)\n?')
SERVER_FORMAT = '#{pid} #{start_time}'
COMMAND_RULE = 'start_command must be a list of one or more strings, or left out'
#: respawn-pane would read a program that starts with "-" as one of its own options (C-R755-20).
PROGRAM_RULE = 'the program of start_command must not start with "-"; give the program as a path, such as ./-x'


def exact_target(target):
    return isinstance(target, str) and EXACT_TARGET.fullmatch(target) is not None


def usable_command(command):
    """A non-empty list of strings, each of which can be an argument of a process and a word of tmux's command
    language: no NUL, and strict UTF-8. A lone surrogate is refused, also one that os.fsencode would turn back into
    an undecodable byte: tmux would get text that is not UTF-8 (C-R755-21)."""
    try:
        return isinstance(command, list) and bool(command) and all(
            isinstance(part, str) and b'\0' not in part.encode('utf-8') for part in command)
    except UnicodeEncodeError:
        return False


class Refused(Exception):
    """The supervisor will not start, or will not type: the sentence says why and never holds the token.
    A refusal of the config holds no text from the config at all: a lane is named by its position."""


class Terminal:
    """What the supervisor needs from a terminal. An adapter implements these; a test fakes them."""

    def exists(self):
        raise NotImplementedError

    def held(self):
        """The terminal as it is now, for the whole of one request, or ``None`` when there is none. An adapter whose
        target can come to mean another terminal returns one that stays on the terminal found here."""
        return self if self.exists() else None

    def foreground(self):
        """The name of the process in the foreground of the terminal, or ``None``."""
        raise NotImplementedError

    def screen(self):
        """The visible text of the terminal."""
        raise NotImplementedError

    def blocked(self):
        """True when typed keys would not reach the program (a scroll or copy mode, a dead pane, input turned off)."""
        return False

    def styled_screen(self):
        """The visible text with its colour and attribute escapes, or ``None`` when the terminal cannot give them.
        A read method for tools/lanescreen (kittrial-v0ym): a grey suggestion differs from typed text only there."""
        return None

    def blocked_detail(self):
        """Why ``blocked()`` is true: ``'dead'`` for a dead pane, ``'mode'`` for anything else, ``None`` if unknown."""
        return None

    def foreground_group(self):
        """The processes of the terminal's foreground process group as ``(name, program)`` pairs. ``None`` has one
        meaning: there is no process table here (not Linux). Whatever else cannot be read or found is the empty list:
        no process was seen in front (kittrial-v0ym R19). ``name`` is the process's own short name and ``program``
        the path of its program file (``None`` if unreadable). A read method for tools/lanescreen (R8): a lane's
        start script is the pane's command, and the harness runs as its child. No command line and no environment is
        read. A process that is stopped or dead (state T, t, Z, X or x) is no member (R11)."""
        return None

    def type_line(self, text):
        """Type ``text`` as the terminal's next input, then Enter. True only if it was typed; False if the
        terminal refused at the moment of typing (it was blocked then), in which case nothing was typed."""
        raise NotImplementedError

    def restart(self, command):
        """Stop what runs in the terminal and start ``command`` (a list of arguments) there. False if the
        terminal is gone or declined, in which case nothing was started."""
        raise NotImplementedError


#: What the single tmux command prints to say which branch ran.
TYPED, REFUSED, RESPAWNED = 'orchestra-typed', 'orchestra-refused', 'orchestra-respawned'


class TmuxTerminal(Terminal):
    BLOCKED_FORMAT = '#{||:#{pane_in_mode},#{||:#{pane_dead},#{||:#{pane_input_off},#{pane_synchronized}}}}'

    def __init__(self, target, tmux='tmux'):
        if not exact_target(target):
            # The sentence never repeats the target: it is the operator's text, not ours.
            raise ValueError(TARGET_RULE)
        self.target, self.tmux = target, tmux
        # The server the pane was found on, (pid, start_time); set on the copy that held() returns.
        self.server = None

    def _run(self, *args):
        done = subprocess.run([self.tmux] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        # Whatever a pane shows is text to read, never a reason to die: undecodable bytes are replaced.
        return done.returncode, done.stdout.decode('utf-8', 'replace')

    def _pane(self):
        """``(%N, server)`` for the target's pane, or ``None`` when there is no such session or pane.

        tmux 3.2a can answer a target that is gone with rc 0 and blanks, or with another pane, so the answer
        counts only when it names the target itself. A held terminal also needs the server it was found on:
        a replacement server numbers its panes from %0 again, so its pane counts as gone. Every call acts by
        this id, never by the name again, and checks the server again in the same tmux command as its action."""
        code, out = self._run('display-message', '-p', '-t', self.target, IDENTITY_FORMAT)
        found = IDENTITY.fullmatch(out) if code == 0 else None
        if found is None:
            return None
        session, pane, pid, start = found.groups()
        if self.server is not None and (pid, start) != self.server:
            return None
        return (pane, (pid, start)) if self.target in (pane, '=%s:' % session) else None

    @staticmethod
    def _same_server(server):
        """A tmux condition that is 1 only on the server ``(pid, start_time)``."""
        return '#{&&:#{==:#{pid},%s},#{==:#{start_time},%s}}' % server

    @staticmethod
    def _from(server, out):
        """What follows the first line of ``out`` when that line names ``server``, else ``None`` (it is gone)."""
        first, _, rest = out.partition('\n')
        return rest if first.split() == list(server) else None

    def exists(self):
        try:
            return self._pane() is not None
        except (OSError, subprocess.SubprocessError):
            return False

    def held(self):
        # The name is looked up here once per request: from now on the target is the %N on this server, so
        # another pane that becomes the session's active one, or a pane of a replacement server, is never
        # checked, restarted or typed to in place of this one.
        found = self._pane()
        if found is None:
            return None
        terminal = copy.copy(self)
        terminal.target, terminal.server = found
        return terminal

    def foreground(self):
        found = self._pane()
        if found is None:
            return None
        pane, server = found
        code, out = self._run('display-message', '-p', '-t', pane, SERVER_FORMAT + '\n#{pane_current_command}')
        shown = self._from(server, out) if code == 0 else None
        return (shown.strip() or None) if shown is not None else None

    def screen(self):
        found = self._pane()
        if found is None:
            return ''
        pane, server = found
        # One tmux command: the server line after the screen is printed by the same server that captured it.
        code, out = self._run('capture-pane', '-p', '-t', pane, ';', 'display-message', '-p', '-t', pane, SERVER_FORMAT)
        if code != 0 or not out.endswith('\n'):
            return ''
        shown, end, last = out[:-1].rpartition('\n')
        return shown + end if last.split() == list(server) else ''

    def blocked(self):
        # In copy or view mode send-keys goes to the mode, not the program; with the pane's input off tmux drops the
        # keys and still answers rc 0; with synchronize-panes on, the keys also go to every other pane of the
        # window (R755-12). Another server's pane is gone. Anything unclear counts as blocked.
        found = self._pane()
        if found is None:
            return True
        pane, server = found
        code, out = self._run('display-message', '-p', '-t', pane,
                              SERVER_FORMAT + ' #{pane_in_mode} #{pane_dead} #{pane_input_off} #{pane_synchronized}')
        return code != 0 or out.split() != list(server) + ['0', '0', '0', '0']

    def styled_screen(self):
        # As screen(), with -e: the escapes stay in, and the server line is checked the same way.
        found = self._pane()
        if found is None:
            return ''
        pane, server = found
        code, out = self._run('capture-pane', '-p', '-e', '-t', pane, ';',
                              'display-message', '-p', '-t', pane, SERVER_FORMAT)
        if code != 0 or not out.endswith('\n'):
            return ''
        shown, end, last = out[:-1].rpartition('\n')
        return shown + end if last.split() == list(server) else ''

    def blocked_detail(self):
        found = self._pane()
        if found is None:
            return None
        pane, server = found
        code, out = self._run('display-message', '-p', '-t', pane, SERVER_FORMAT + ' #{pane_dead}')
        if code != 0 or out.split()[:2] != list(server):
            return None
        return 'dead' if out.split()[2:] == ['1'] else 'mode'

    #: Where the process table is read; a test points it at a fake one. Only where it is no folder (not Linux) does
    #: foreground_group() answer None.
    proc = '/proc'
    #: At most this many processes of the pane are looked at, the nearest first.
    GROUP_LIMIT = 512
    #: The states of a process that can read no input: stopped, traced, zombie, dead (R11).
    NOT_LIVE = ('T', 't', 'Z', 'X', 'x')

    def foreground_group(self):
        # None only when there is no process table, and that is asked first (R19). Every other failure is the empty
        # list, also a table that is there and cannot be looked at: a harness that cannot be seen is not in front.
        try:
            if not stat.S_ISDIR(os.stat(self.proc).st_mode):
                return None
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            return []
        try:
            found = self._pane()
            if found is None:
                return []
            pane, server = found
            code, out = self._run('display-message', '-p', '-t', pane, SERVER_FORMAT + ' #{pane_pid}')
            words = out.split()
            if code != 0 or words[:2] != list(server) or len(words) != 3 or not words[2].isdigit():
                return []
            # Only the pane's own process and its descendants are read: /proc/PID/stat for the name and the groups,
            # /proc/PID/exe for the program file. The foreground group of the pane's terminal is in the stat of
            # the pane's process (its tpgid).
            # The tree is read the nearest first (A-06), and a child counts only while its parent is the process that
            # listed it: a number that was used again for another process is not followed.
            first = self._stat(words[2])
            if first is None:
                return []   # the entry of the pane's process is gone or cannot be read
            if first[4] <= 0:
                return []   # its terminal has no foreground group
            foreground, seen, todo, members, position = first[4], set(), [(words[2], None)], [], 0
            while position < len(todo) and len(seen) < self.GROUP_LIMIT:
                pid, parent = todo[position]
                position += 1
                if pid in seen:
                    continue
                seen.add(pid)
                facts = self._stat(pid)
                if facts is None or (parent is not None and facts[2] != parent):
                    continue
                state, name, _, group, _ = facts
                if group == foreground and state not in self.NOT_LIVE:
                    members.append((name, self._program(pid)))
                todo.extend((child, int(pid)) for child in self._children(pid))
            return members
        except (OSError, subprocess.SubprocessError):
            return []

    def _stat(self, pid):
        """``(state, name, parent, process group, foreground group of its terminal)`` from /proc/PID/stat, or
        ``None``."""
        try:
            with open(os.path.join(self.proc, pid, 'stat'), 'rb') as handle:
                text = handle.read().decode('utf-8', 'replace')
        except OSError:
            return None
        head, close, tail = text.rpartition(')')
        fields = tail.split()
        if not close or '(' not in head or len(fields) < 6:
            return None
        try:
            return fields[0], head.partition('(')[2], int(fields[1]), int(fields[2]), int(fields[5])
        except ValueError:
            return None

    def _program(self, pid):
        try:
            return os.readlink(os.path.join(self.proc, pid, 'exe'))
        except OSError:
            return None

    def _children(self, pid):
        found = []
        try:
            tasks = os.listdir(os.path.join(self.proc, pid, 'task'))
        except OSError:
            return found
        for task in tasks:
            try:
                with open(os.path.join(self.proc, pid, 'task', task, 'children'), 'rb') as handle:
                    found += [word for word in handle.read().decode('ascii', 'replace').split() if word.isdigit()]
            except OSError:
                pass
        return found

    @staticmethod
    def _quoted(text):
        # One double-quoted word of tmux's own command language: what it must not read as syntax is escaped.
        return '"%s"' % ''.join('\\' + c if c in '\\"$;#~' else c for c in text)

    def type_line(self, text):
        found = self._pane()
        if found is None:
            return False
        pane, server = found
        # The checks and the keys are ONE tmux command, so neither a scroll nor a replacement server can slip in
        # between; which branch ran is read back from the same command's own output. "--" ends send-keys' options,
        # so a text that starts with "-" is typed as it is.
        send = 'send-keys -t %s -l -- %s ; send-keys -t %s Enter ; display-message -p %s' % (
            pane, self._quoted(text), pane, TYPED)
        condition = '#{?%s,%s,1}' % (self._same_server(server), self.BLOCKED_FORMAT)
        code, out = self._run('if-shell', '-F', '-t', pane, condition, 'display-message -p %s' % REFUSED, send)
        return code == 0 and out.split()[-1:] == [TYPED]

    def restart(self, command):
        import shlex
        found = self._pane()
        if found is None:
            return False
        pane, server = found
        # The respawn runs only in the branch of the server check, in the same tmux command (R755-13).
        respawn = 'respawn-pane -k -t %s %s ; display-message -p %s' % (
            pane, self._quoted(' '.join(shlex.quote(part) for part in command)), RESPAWNED)
        code, out = self._run('if-shell', '-F', '-t', pane, self._same_server(server), respawn,
                              'display-message -p %s' % REFUSED)
        return code == 0 and out.split()[-1:] == [RESPAWNED]


def check_config_file(path):
    """Refuse a config that others could read or that is not the file it names (it holds the token)."""
    handle = open_config(path)
    handle.close()


def open_config(path):
    """The config as a text file opened without following a link, judged by fstat of the SAME open file."""
    if os.name != 'posix':
        raise Refused('the permissions of the config file cannot be checked on this system')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise Refused('the config file is a symbolic link; give the file itself')
        raise Refused('the config file cannot be read')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused('the config file is not a regular file')
        if info.st_mode & 0o077:
            raise Refused('the config file is readable by its group or others; run chmod 600 on it')
        if info.st_uid != os.getuid():
            raise Refused('the config file belongs to another user')
        return os.fdopen(fd, encoding='utf-8')
    except BaseException:
        os.close(fd)
        raise


def load_config(path):
    with open_config(path) as handle:
        config = json.load(handle)
    token = config.get('token')
    if not isinstance(config.get('server'), str) or not isinstance(token, str) or not token \
            or not isinstance(config.get('lanes'), dict) or not config['lanes']:
        raise Refused('the config needs server, token and lanes')
    # A refusal names the lane by its position in the file: its key is the operator's text and may be anything.
    for number, setting in enumerate(config['lanes'].values(), 1):
        if not isinstance(setting, dict) or not isinstance(setting.get('target'), str) \
                or not isinstance(setting.get('harness'), str) or not isinstance(setting.get('prompt'), str):
            raise Refused('lane %d needs target, harness and prompt' % number)
        if not exact_target(setting['target']):
            raise Refused('lane %d: %s' % (number, TARGET_RULE))
        if not setting['prompt'].strip():
            raise Refused('lane %d needs a prompt pattern that is not empty' % number)
        if 'start_command' in setting and not usable_command(setting['start_command']):
            raise Refused('lane %d: %s' % (number, COMMAND_RULE))
        if 'start_command' in setting and setting['start_command'][0].startswith('-'):
            raise Refused('lane %d: %s' % (number, PROGRAM_RULE))
        re.compile(setting['prompt'])
    return config


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The Authorization header goes to the configured server and nowhere else: a redirect is an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'redirects are not followed', headers, fp)


NUDGE_ID = re.compile(r'nudge-[0-9a-f]{24}')


class Api:
    """The four routes of the carrier and nothing else; the token goes only in the Authorization header."""

    def __init__(self, server, token, opener=None):
        self.server, self.token = server.rstrip('/'), token
        self.opener = opener or urllib.request.build_opener(_NoRedirect).open

    def call(self, method, path, body=None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        request = urllib.request.Request(self.server + path, data=data, method=method,
                                         headers={'Authorization': 'Bearer ' + self.token,
                                                  'Content-Type': 'application/json'})
        try:
            with self.opener(request, timeout=30) as answer:
                return json.loads(answer.read().decode('utf-8') or '{}')
        except urllib.error.HTTPError as error:
            raise Refused('the server answered %s for %s %s' % (error.code, method, path))
        except (OSError, ValueError):
            raise Refused('the server could not be reached for %s %s' % (method, path))

    def heartbeat(self, lanes):
        return self.call('POST', '/v1/me/carrier', {'kind': 'supervisor', 'lanes': sorted(lanes)})

    def pending(self):
        return self.call('GET', '/v1/me/nudges').get('items') or []

    def claim(self, nudge_id):
        return self.call('POST', '/v1/me/nudges/%s/claim' % nudge_id, {})

    def outcome(self, nudge_id, outcome, detail=None):
        body = {'outcome': outcome}
        if detail:
            body['detail'] = detail
        return self.call('POST', '/v1/me/nudges/%s/outcome' % nudge_id, body)


def at_prompt(terminal, setting):
    """True only when the foreground process is the lane's harness and its last screen line is its prompt."""
    if terminal.blocked():
        return False
    foreground = terminal.foreground()
    if not foreground or os.path.basename(foreground) != setting['harness']:
        return False
    lines = [line for line in terminal.screen().splitlines() if line.strip()]
    return bool(lines) and re.fullmatch(setting['prompt'], lines[-1]) is not None


class Supervisor:
    def __init__(self, api, config, terminals, clock=time.time, sleep=time.sleep, log=None):
        self.api, self.config, self.terminals = api, config, terminals
        self.clock, self.sleep = clock, sleep
        self.typed = {}
        self.log = log or (lambda line: print(line, flush=True))

    def say(self, line):
        # The token is never part of a line, whatever the line was built from.
        self.log(line.replace(self.config['token'], '***'))

    def poll(self):
        """One pass: heartbeat, then each request for a configured lane. Returns how many were answered."""
        lanes = self.config['lanes']
        self.api.heartbeat(lanes)
        answered = 0
        for item in self.api.pending():
            nudge_id, lane = item.get('id'), item.get('lane')
            # Nothing the server sent reaches a URL or a log line before it matches the closed pattern.
            if not isinstance(nudge_id, str) or not NUDGE_ID.fullmatch(nudge_id):
                self.say('a request with an unexpected id was skipped')
                continue
            if lane not in lanes:
                continue
            claimed = self.api.claim(nudge_id)
            if not claimed.get('claimed'):
                self.say('%s: not claimed' % nudge_id)
                continue
            try:
                outcome, detail = self.carry(item, lanes[lane], lane)
            except (OSError, subprocess.SubprocessError):
                # The terminal failed under us: answer rather than die holding the claim.
                outcome, detail = 'failed', 'no-session'
            self.api.outcome(nudge_id, outcome, detail)
            self.say('%s: %s%s' % (nudge_id, outcome, ' ' + detail if detail else ''))
            answered += 1
        return answered

    def carry(self, item, setting, lane):
        """``(outcome, detail)`` for one claimed request. The only call that types is the one at the end, and it
        types to the terminal that was held at the start and passed the prompt check, never to another."""
        text = nudge_messages.text_for(item.get('message'), item.get('message_set'))
        if text is None:
            return 'unsupported', None
        terminal = self.terminals[lane]
        now = self.clock()
        if now - self.typed.get(lane, -COALESCE_SECONDS) < COALESCE_SECONDS:
            return 'coalesced', None
        restarted = False
        if item['message'] == 'restart':
            command = setting.get('start_command')
            if not command:
                return 'failed', 'start-failed'
            terminal = terminal.held()
            if terminal is None:
                return 'failed', 'no-session'
            if terminal.restart(command) is False:
                return 'failed', 'start-failed' if terminal.exists() else 'no-session'
            deadline = self.clock() + RESTART_WAIT
            while not at_prompt(terminal, setting):
                if not terminal.exists():
                    return 'failed', 'no-session'
                if self.clock() >= deadline:
                    return 'failed', 'start-failed'
                self.sleep(1)
            restarted = True
        else:
            terminal = terminal.held()
            if terminal is None:
                return 'failed', 'no-session'
        # Not at its prompt, or blocked after the check: nothing was typed, so nothing is reported delivered.
        if not at_prompt(terminal, setting) or not terminal.type_line(text):
            return 'failed', 'not-at-prompt' if terminal.exists() else 'no-session'
        # The five minutes count from the typing, not from the request's arrival (a restart can wait a minute).
        self.typed[lane] = self.clock()
        return ('restarted' if restarted else 'delivered'), None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Reference lane nudge supervisor (a program to copy).')
    parser.add_argument('--config', required=True, help='a JSON file, mode 600, holding the server, the token and the lanes')
    parser.add_argument('--once', action='store_true', help='poll once and exit')
    parser.add_argument('--interval', type=int, default=POLL_FLOOR, help='seconds between polls (at least %d)' % POLL_FLOOR)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except (Refused, ValueError, OSError, re.error) as error:
        print('nudge supervisor: refused to start: %s' % (error if isinstance(error, Refused) else 'the config is not valid'),
              file=sys.stderr)
        return 2
    terminals = {lane: TmuxTerminal(setting['target']) for lane, setting in config['lanes'].items()}
    supervisor = Supervisor(Api(config['server'], config['token']), config, terminals)
    interval = max(POLL_FLOOR, args.interval)
    while True:
        try:
            supervisor.poll()
        except Refused as error:
            supervisor.say('poll failed: %s' % error)
        if args.once:
            return 0
        time.sleep(interval)


if __name__ == '__main__':
    sys.exit(main())
