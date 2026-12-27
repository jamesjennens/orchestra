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
import secrets
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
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

    def resolve(self):
        """A ``coordinators.Look`` at the pane the target names now; only a watch with coordinators asks."""
        raise NotImplementedError

    def held_as(self, look):
        """``held()``, but ``None`` unless it is the pane that ``look`` found."""
        raise NotImplementedError

    def restart(self, command):
        """Stop what runs in the terminal and start ``command`` (a list of arguments) there. False if the
        terminal is gone or declined, in which case nothing was started."""
        raise NotImplementedError


#: What the single tmux command prints to say which branch ran.
TYPED, REFUSED, RESPAWNED = 'orchestra-typed', 'orchestra-refused', 'orchestra-respawned'


def default_socket():
    """The path of the socket that tmux uses with no -L and no -S, by tmux's own rule. Empty where there is no user
    id to name it by: no answer of tmux is about that socket, so none proves that a server is gone."""
    inside = os.environ.get('TMUX', '').split(',')[0]
    if not inside and not hasattr(os, 'getuid'):
        return ''
    base = os.path.realpath(os.environ.get('TMUX_TMPDIR') or '/tmp')
    return inside or '%s/tmux-%d/default' % (base, os.getuid())


class NoTerminal(Terminal):
    """A lane that had no pane when it was looked for, and has none for the rest of the request."""

    def exists(self):
        return False


class TmuxTerminal(Terminal):
    BLOCKED_FORMAT = '#{||:#{pane_in_mode},#{||:#{pane_dead},#{||:#{pane_input_off},#{pane_synchronized}}}}'

    def __init__(self, target, tmux='tmux', socket=None):
        if not exact_target(target):
            # The sentence never repeats the target: it is the operator's text, not ours.
            raise ValueError(TARGET_RULE)
        self.target, self.tmux = target, tmux
        #: The server socket ``tmux`` uses, when it is not the one tmux would choose by itself.
        self.socket = socket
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


    # What the coordinator watch asks (kittrial-5bb.747). Every call below is read-only or acts on a bound pane id
    # with its whole identity checked in the same tmux command; none of them uses the target, resolve() apart.

    #: The session is on a line of its own: any other separator could also stand inside a name.
    LOOK_FORMAT = '#{session_name}\n#{pid}|#{pane_id}|#{pane_pid}|#{pane_dead}|#{pane_current_command}'
    LOOK = re.compile(r'(.*)\n([0-9]+)\|(%[0-9]+)\|([0-9]+)\|([01])\|(.*)\n?')

    def _call(self, args, seconds):
        """``(kind, output)`` of one bounded tmux call: ``ok``, ``no-server``, ``absent`` or ``error``. Output that is
        not strict UTF-8 is an error, never text. -u: without it tmux prints ``_`` for every other character when
        this program runs with no UTF-8 locale, as a service does."""
        try:
            done = subprocess.run([self.tmux, '-u'] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=seconds)
            out, err = done.stdout.decode('utf-8'), done.stderr.decode('utf-8').strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            return 'error', ''
        if done.returncode == 0:
            return 'ok', out
        # After a reboot there is no socket at all, and tmux says so in other words. Only these two sentences, and only
        # about the socket this program uses, are an absence; any other failure to connect proves nothing.
        socket = self.socket or default_socket()
        if socket and err in ('no server running on ' + socket,
                              'error connecting to %s (No such file or directory)' % socket):
            return 'no-server', ''
        return ('absent' if re.match("can't find (session|window|pane)", err) else 'error'), ''

    def _look(self, target, wanted):
        """A look at ``target``, which must turn out to be the pane or the session ``wanted`` names. tmux 3.2a answers a
        target that is not there with rc 0 and blanks, or with another pane: both are a confirmed absence."""
        from coordinators import Look
        kind, out = self._call(['display-message', '-p', '-t', target, self.LOOK_FORMAT], 5)
        if kind == 'error':
            return Look('unchecked')
        if kind != 'ok':
            return Look(kind)
        found = self.LOOK.fullmatch(out)
        if found is None or wanted not in (found.group(3), '=%s:' % found.group(1)):
            return Look('absent')
        _, server, pane, pid, dead, command = found.groups()
        return Look('found', server, pane, pid, dead == '1', command)

    def resolve(self):
        return self._look(self.target, self.target)

    def look(self, binding):
        """A look at the bound pane. When it is gone, a second read says which server is there now."""
        from coordinators import Look
        found = self._look(binding['pane_id'], binding['pane_id'])
        if found.kind != 'absent':
            return found
        kind, out = self._call(['list-panes', '-a', '-F', '#{pid}'], 5)
        servers = set(out.split())
        if kind != 'ok' or len(servers) != 1:
            return Look('unchecked')
        return Look('absent', servers.pop())

    def held_as(self, look):
        try:
            terminal = self.held()
        except (OSError, subprocess.SubprocessError):
            return None
        return terminal if terminal is not None and (terminal.server[0], terminal.target) == look[1:3] else None

    def observe(self, binding, seconds):
        """One ``coordinators.Shot`` of the bound pane from ONE tmux command, or ``None``. A fresh nonce separates the
        parts, so nothing that a pane shows can pass for a separator."""
        import coordinators
        pane, nonce = binding['pane_id'], 'k747-' + secrets.token_hex(8)
        fields = '|'.join(('#{pid}', '#{pane_id}', '#{pane_pid}', self.BLOCKED_FORMAT, '#{pane_dead}', '#{pane_width}',
                           '#{pane_current_command}'))
        mark, who = [';', 'display-message', '-p', nonce, ';'], ['display-message', '-p', '-t', pane, fields]
        kind, out = self._call(['list-clients', '-F', '#{client_activity}'] + mark + who + mark
                               + ['capture-pane', '-p', '-e', '-J', '-t', pane] + mark
                               + ['capture-pane', '-p', '-J', '-t', pane] + mark + who, seconds)
        parts = out.split(nonce + '\n')
        if kind != 'ok' or len(parts) != 5:
            return None
        clients, before, styled, plain, after = parts
        return coordinators.Shot(clients, before.rstrip('\n'), styled, plain, after.rstrip('\n'))

    @staticmethod
    def _bound(binding):
        """A tmux condition that is 1 only for the bound pane, with its harness in front, taking keys, and alone in
        taking them. Positive comparisons only: tmux 3.2a has no ``#{!:}`` and types where one stands."""
        checks = ['#{==:#{%s},%s}' % pair for pair in (
            ('pid', binding['server_pid']), ('pane_id', binding['pane_id']), ('pane_pid', binding['pane_pid']),
            ('pane_current_command', binding['harness']))] + ['#{==:%s,0}' % TmuxTerminal.BLOCKED_FORMAT]
        condition = checks.pop()
        while checks:
            condition = '#{&&:%s,%s}' % (checks.pop(), condition)
        return condition

    @staticmethod
    def _on_screen(row):
        """A tmux condition that is true only while a row of the visible screen is exactly ``row``, alone or between the
        side borders of a box; blanks at its end do not count. It is the row's number, and 0 or nothing when there is
        none, so it stands as it is: compared with 0, an answer of nothing would pass."""
        import pane_classifier
        # First for the search, an extended regular expression; then for the format around it.
        row = re.sub(r'[][\\.()*+?{}|^$]', r'\\\g<0>', row)
        side = '(%s)' % '|'.join('\\' + one if one == '|' else one for one in pane_classifier.BORDERS)
        return '#{C/r:%s}' % re.sub('[#,}]', r'#\g<0>', '^(%s|%s%s *%s)$' % (row, side, row, side))

    def _key(self, binding, keys, seconds, row=None):
        """``typed`` or ``refused`` only when tmux says exactly that; anything else is ``ambiguous``. ``row``: what must
        also be on the screen at that moment."""
        import coordinators
        if not coordinators.usable_binding(binding):
            return coordinators.REFUSED
        condition = self._bound(binding)
        if row is not None:
            condition = '#{&&:%s,%s}' % (self._on_screen(row), condition)
        send = 'send-keys -t %s %s ; display-message -p %s' % (self._quoted(binding['pane_id']), keys, TYPED)
        kind, out = self._call(['if-shell', '-F', '-t', binding['pane_id'], condition, send,
                                'display-message -p %s' % REFUSED], seconds)
        return {TYPED: coordinators.TYPED, REFUSED: coordinators.REFUSED}.get(
            out.strip() if kind == 'ok' else None, coordinators.AMBIGUOUS)

    def type_text(self, binding, text, seconds):
        """Type ``text`` into the bound pane, and no Enter."""
        return self._key(binding, '-l -- ' + self._quoted(text), seconds)

    def press_enter(self, binding, row, seconds):
        """Press Enter in the bound pane while ``row``, the box row with the prompt sign and our line, is on its screen. A
        dialog that opened since the last look has taken its place, and gets no Enter."""
        return self._key(binding, 'Enter', seconds, row)


def check_config_file(path):
    """Refuse a config that others could read or that is not the file it names (it holds the token)."""
    handle = open_config(path)
    handle.close()


def open_config(path):
    """The config as a text file opened without following a link, judged by fstat of the SAME open file."""
    if os.name != 'posix' or not all(hasattr(os, name) for name in ('getuid', 'O_NOFOLLOW', 'O_NONBLOCK')):
        raise Refused('the permissions of the config file cannot be checked on this system')
    try:
        # O_NONBLOCK: a FIFO is refused below, it never holds up the start (kittrial-5bb.747).
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
        opened = os.fstat(handle.fileno())
    watched = isinstance(config, dict) and 'coordinators' in config
    if watched and config.get('lanes', {}) == {}:
        # A config with coordinators only needs no server and holds no credential.
        config['lanes'] = {}
        check_coordinators(config, path, opened)
        return config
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
    if watched:
        check_coordinators(config, path, opened)
    return config


def check_coordinators(config, path, opened):
    """The rules for ``coordinators`` (kittrial-5bb.747). The file they come from must be reached by a trusted chain of
    directories; a config with lanes only keeps the older rule."""
    import coordinators
    import trusted_files
    try:
        found = trusted_files.identity(os.path.abspath(path))
    except (OSError, trusted_files.Unsafe):
        found = None
    if found is None or found.key != (opened.st_dev, opened.st_ino):
        raise Refused('a config with coordinators must be in a directory that only you and root can change, '
                      'up to the root')
    try:
        coordinators.check_config(config, path, exact_target, TARGET_RULE)
    except coordinators.ConfigError as error:
        raise Refused(str(error))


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
    def __init__(self, api, config, terminals, clock=time.time, sleep=time.sleep, log=None, watch=None):
        self.api, self.config, self.terminals = api, config, terminals
        self.clock, self.sleep = clock, sleep
        self.typed = {}
        #: The coordinator watch (kittrial-5bb.747), or ``None``: then the lane path is as it was.
        self.watch = watch
        self.log = log or (lambda line: print(line, flush=True))

    def say(self, line):
        # The token is never part of a line, whatever the line was built from.
        token = self.config.get('token')
        self.log(line.replace(token, '***') if token else line)

    def run_once(self):
        """One pass of each half. With a watch, neither half's failure keeps the other from running."""
        if self.config['lanes']:
            try:
                self.poll()
            except Refused as error:
                self.say('poll failed: %s' % error)
            except Exception as error:
                if self.watch is None:
                    raise
                self.say('poll failed: %s' % type(error).__name__)
        if self.watch is not None:
            try:
                self.watch.tick()
            except Exception as error:
                self.say('coordinator watch failed: %s' % type(error).__name__)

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
            if self.watch is None:
                answer = self.serve(item, lanes, self.terminals[lane])
            else:
                number = list(lanes).index(lane) + 1
                shown = lane if re.fullmatch('[A-Za-z0-9_.-]{1,64}', lane) else 'lane-%d' % number
                answer = self.watch.carry_lane(
                    lane, shown, lambda terminal, item=item: self.serve(item, lanes, terminal or NoTerminal()))
            if answer is None:
                continue
            outcome, detail = answer
            self.api.outcome(nudge_id, outcome, detail)
            self.say('%s: %s%s' % (nudge_id, outcome, ' ' + detail if detail else ''))
            answered += 1
        return answered

    def serve(self, item, lanes, terminal):
        """Claim one request and carry it: ``(outcome, detail)``, or ``None`` when it was not claimed."""
        nudge_id, lane = item['id'], item['lane']
        if not self.api.claim(nudge_id).get('claimed'):
            self.say('%s: not claimed' % nudge_id)
            return None
        try:
            return self.carry(item, lanes[lane], lane, terminal)
        except (OSError, subprocess.SubprocessError):
            # The terminal failed under us: answer rather than die holding the claim.
            return 'failed', 'no-session'

    def carry(self, item, setting, lane, terminal):
        """``(outcome, detail)`` for one claimed request. The only call that types is the one at the end, and it
        types to the terminal that was held at the start and passed the prompt check, never to another."""
        text = nudge_messages.text_for(item.get('message'), item.get('message_set'))
        if text is None:
            return 'unsupported', None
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


def change_state(watch, args):
    """The two commands that change the watch's state by hand. They wait for nobody: a busy lock is refused."""
    import trusted_files
    try:
        if watch is None:
            raise trusted_files.Unsafe('no-coordinators')
        if args.init_coordinator_state:
            watch.init_state()
        if args.enroll is not None:
            watch.enroll(args.enroll)
    except (OSError, trusted_files.Missing, trusted_files.Unsafe) as error:
        print('nudge supervisor: refused: %s' % (error if isinstance(error, trusted_files.Unsafe) else 'file'),
              file=sys.stderr)
        return 2
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Reference lane nudge supervisor (a program to copy).')
    parser.add_argument('--config', required=True, help='a JSON file, mode 600, holding the server, the token and the lanes')
    parser.add_argument('--init-coordinator-state', action='store_true',
                        help='create the empty state file of the coordinator watch, once, and exit')
    parser.add_argument('--enroll', metavar='LABEL',
                        help='forget the pane this coordinator was bound to, so that the next pass binds it again, and exit')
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
    watch = None
    if 'coordinators' in config:
        import coordinators
        watch = coordinators.Watch(
            config, args.config, {label: TmuxTerminal(entry['target'])
                                  for label, entry in coordinators.tmux_entries(config).items()},
            clock=time.time, lanes=terminals)
    if args.init_coordinator_state or args.enroll is not None:
        return change_state(watch, args)
    api = Api(config['server'], config['token']) if config['lanes'] else None
    supervisor = Supervisor(api, config, terminals, watch=watch)
    if watch is not None:
        watch.log = supervisor.say  # which keeps the token out of every line
    interval = max(POLL_FLOOR, args.interval)
    while True:
        supervisor.run_once()
        if args.once:
            return 0
        time.sleep(interval)


if __name__ == '__main__':
    sys.exit(main())
