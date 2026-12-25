# Reference lane nudge supervisor (kittrial-5bb.415)

A program to **copy and adapt**, as `tools/wake/` is: not a service the kit runs. Run it as the lane's
own user, on the host where the lane's terminal is. The contract is `docs/NUDGE_CARRIER.md`.

    python3 supervisor.py --config /home/you/.orchestra/nudge.json            # loops, 30 s apart
    python3 supervisor.py --config /home/you/.orchestra/nudge.json --once     # one poll

## What it does

Each poll it sends a heartbeat (`POST /v1/me/carrier`, the lanes it reaches), reads its own open
requests (`GET /v1/me/nudges`), and for each request for a lane in its config it claims it, then:

1. `resume`: types the kit's fixed text and Enter in the pane found for the request (see "The target must be
   exact"). Exactly this is checked, and at these times:
   - **Before the send**, in separate tmux calls: the pane is not blocked, its foreground process is the lane's
     configured `harness`, and the last non-empty screen line matches its `prompt` **in full** (an empty pattern is
     refused at start). This is an observation made before the send: the harness or the screen can change after it,
     and the foreground and prompt are not looked at again.
   - **In the same tmux command as the send** (one `if-shell -F`): the pane is on the tmux server it was found on (the
     server's pid and start time) and is not blocked. Blocked is: in tmux copy or scroll mode, dead, its input turned
     off (`select-pane -d`), or its window has `synchronize-panes` on (the keys would also go to every other pane of
     the window). If either fails, nothing is typed.
   - **The acknowledgement:** that command prints which branch ran, and `delivered` means tmux ran the `send-keys` of
     the typing branch. It does not say that the harness has read the line; that happens later, in the harness.

   The text is given to `send-keys -l` after `--`, so a text that starts with `-` is typed as it is. Not at the prompt
   or blocked: nothing is typed and the answer is `failed not-at-prompt`; no terminal, or one that went away on the
   way (a replaced tmux server included), is `failed no-session`. Only a line that was typed starts the five minutes
   of point 4.
2. `restart`: restarts the lane's own `start_command` in the terminal, waits up to a minute for the harness
   at its prompt, then types the fixed `restart` text (`restarted`), all in the one pane found at the beginning. The
   respawn runs only in the branch of an `if-shell -F` that checks, in the same tmux command, that the server is the
   one the pane was found on; the typing is checked as in point 1.
   - `failed start-failed`: the lane has no `start_command`; or tmux refused the respawn and the pane is still there
     (nothing was started, nothing is waited for); or the harness was not at its prompt within the minute. A pane whose
     input is off, or whose window has `synchronize-panes` on, stays so through a restart, so it is restarted and then
     ends here.
   - `failed no-session`: there was no pane, or it went away or its tmux server was replaced before the respawn, and
     nothing was started; or the pane went away, or its server was replaced, after the respawn: then the restart was
     already carried out in it (for example, the command exited at once), and nothing is typed.
   - `failed not-at-prompt`: the harness reached its prompt, and left it or was blocked before the typing.
3. A terminal that fails under it (tmux timeout, tmux gone) is answered `failed no-session`; the supervisor does
   not die holding the claim. A request id that is not `nudge-` and 24 hex digits is skipped and never used in a
   URL or a log line.
4. An unknown message key or message-set version is `unsupported` and nothing is typed. A lane that was
   typed to in the last five minutes is `coalesced`. The five minutes count from the moment the line was typed, so
   the wait of a restart does not shorten them.

The text typed is always from `nudge_messages.py` of this kit, never from the server. It never reads a
task, a comment or the board: it calls those four routes and no others.

## The target must be exact

Each lane's `target` must have one of two forms:

- `=SESSION:` (the active pane of the session with exactly this name). SESSION is 1 to 64 characters, each an ASCII
  letter, a digit, `_` or `-`. Write the `=` and the `:`.
- `%N` (a pane id, as `tmux display-message -p '#{pane_id}'` prints it in that pane).

Anything else is **refused at start**: a name without the `=` or the `:` (`orc-x`, `=orc-x`), a window or pane number
(`=orc-x:0.1`), a session id (`$0`), any other character in the name. The refusal states the two forms and names the
lane by its position in the file ("lane 3"); it never repeats the lane's key, the target or any other text of the
config. The program never rewrites a target. Rename a session whose name does not fit, or use its `%N`.

Why (seen on tmux 3.2a): with only `orc-x2` running, `-t orc-x` reached `orc-x2`; and a target with a window or pane
number that did not exist was answered with another pane of the session.

When a request goes on to terminal work, the supervisor asks tmux once for the target's session name and pane id, and
for the server that answers (its pid and start time). Requests answered before that do not look the target up: one
that is `unsupported`, one that is `coalesced`, and a `restart` for a lane with no `start_command`
(`failed start-failed`). The session name must be exactly SESSION, or the pane id exactly `%N`. Any other answer, or
none, means there is no session: nothing is typed, nothing is restarted, and a `resume` or a `restart` is answered
`failed no-session`. Everything after that, the checks, the restart, the wait for the prompt and the typing, goes to
that one `%N` on that one server, and the name is not looked up again. Before each of these steps the pane is asked
for by its id; if it is gone, nothing is typed and the answer is `failed no-session`, also when a restart was already
carried out in it. (kittrial-5bb.755)

A `%N` is unique only during one life of a tmux server: a server started again on the same socket numbers its panes
from `%0` again. So every tmux command after the first checks the server together with its action, in the same
command: `display-message` and `capture-pane` print the server's pid and start time with their answer, and the
typing and the respawn run only in the branch of an `if-shell -F` that compares them. Another server counts as gone:
nothing more is typed or respawned and the answer is `failed no-session`; but a replacement noticed after the respawn
comes after a restart that was already carried out in the pane. One replacement is not noticed: tmux gives the start
time in whole seconds, so a new server that got the old server's pid and started within the same second as it looks
like the old one. That needs the pid to be reused within one second; it is an accepted residual.

`start_command` is a list of one or more strings, or is left out (then a `restart` is `failed start-failed`). Each
string must be strict UTF-8 text with no NUL (JSON's `\udcff`, a lone surrogate, is refused: tmux would get text that
is not UTF-8). Anything else is refused at start in the same way, by the lane's position. The program (the first
string) must not start with `-`, which tmux would read as an option: give it as a path (`./-x`).

## The config holds the credential

`nudge.json` (see `nudge.json.example`) holds the `nudges` credential's token. The program **refuses to
start** if the file is a symbolic link, is not a regular file, belongs to another user, or is readable by
its group or others (`chmod 600`). It never prints the token: not in a log line, not in an error. The file is opened without following a link and judged by `fstat` of that same open file. The token goes
only in the `Authorization` header to the configured server; a redirect is refused, never followed.

Get the credential from the account that owns the lane: make an agent for that account with the scope
`nudges` (and only that scope), granted the lane's project. The scope is never combined with another.

## Coordinators (kittrial-5bb.747)

The same program can watch coordinator sessions on this host: it wakes one whose dated items have passed, and says when
one is gone. See "Coordinator watch" in `docs/NUDGE_CARRIER.md` for what it does and does not promise. The config gains
two keys (`nudge.json.example` shows them; leave them out and nothing changes):

- `coordinators`: up to 50 entries, by label (letters, digits, `_`, `.`, `-`). Kind `tmux` needs `target` (the same two
  exact forms as a lane, and never one that another entry names), `harness`, `intake_log`, and `snooze_file` or
  `due_file` or both. Kind `desktop` is only listed, as `not-watched (other host)`.
- `coordinator_files`: `lock`, `state` and `status`, three paths of its own.

A config with coordinators and no lanes needs no `server` and no `token`.

`snooze_file` and `due_file` are `{task: {"reason": ..., "until": ..., "set": ...}}`; `until` is an ISO time with an
offset (`2026-12-22T11:00Z`). The intake log has one line per intake pass, `<ISO UTC time> INTAKE`; the last one in the
file counts. Every file must belong to you, be mode 600, have a path with no link in it, and have a path of its own: two
entries cannot share one. Every directory above it, up to `/`, must belong to you or root and be writable by no one else,
the config's too. `/tmp` is therefore refused.

    python3 supervisor.py --config nudge.json --init-coordinator-state   # once, before the first run
    python3 supervisor.py --config nudge.json --enroll LABEL             # after a session was replaced

The first pass that finds the harness in the target's pane binds that pane; from then on the target is not used. A pane
that goes away or is replaced stays `down` until you run `--enroll`. A state file that is missing or damaged stops all
typing (lanes included) and is never reset for you.

Each report is one line of JSON on stdout; `! ` begins an alert, `- ` a notice. When nothing can be typed for
now, `last_outcome` in the status file says why: `busy`, `blocked` (scrolled, or its input is off), `narrow-pane`,
`human-active`, `guard` (tmux refused at the last moment), `box-changed` (two looks did not agree) or `identity-changed` (the look before
the text did not show the bound pane). Once every attempt for a due item has been held like that for an hour, `nudge-held <code>` is said, and
again every six hours; leave copy mode, widen the pane, or run the intake yourself. `state-write-failed`
is also said when only the status file could not be written. `pane-unreadable` with no nudge due means that tmux has not
answered for that pane twice in a row: nothing is known about it.

## Limits of this reference

It is tested with a fake terminal and on a private tmux server; the tmux adapter is a thin one (`display-message`, `capture-pane`,
`if-shell` with `send-keys`, `respawn-pane`); the target from the config is only looked up, and the pane id found, on the server found, is what it acts on. Check your harness's prompt pattern by hand before you trust it, as the wake
README says of its own command. One instance per lane set: with lanes only it keeps no lock file.
