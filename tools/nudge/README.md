# Reference lane nudge supervisor (kittrial-5bb.415)

A program to **copy and adapt**, as `tools/wake/` is: not a service the kit runs. Run it as the lane's
own user, on the host where the lane's terminal is. The contract is `docs/NUDGE_CARRIER.md`.

    python3 supervisor.py --config /home/you/.orchestra/nudge.json            # loops, 30 s apart
    python3 supervisor.py --config /home/you/.orchestra/nudge.json --once     # one poll

## What it does

Each poll it sends a heartbeat (`POST /v1/me/carrier`, the lanes it reaches), reads its own open
requests (`GET /v1/me/nudges`), and for each request for a lane in its config it claims it, then:

1. `resume`: types the kit's fixed text and Enter, **only if** the terminal's foreground process is the
   lane's configured `harness` and the last non-empty screen line matches its `prompt` **in full** (an empty pattern is refused at start), and
   the pane is not blocked: not in tmux copy or scroll mode, not dead, its input not turned off (`select-pane -d`), and its window
   without `synchronize-panes` (with it on, the keys would also go to every other pane of the window).
   The pane is found once per request: the pane that is checked is the pane that is typed to, also when another pane
   becomes the active one in between. The last blocked check and the typing are one tmux `if-shell -F` command that
   prints which branch ran; if the pane turned blocked after the earlier look, nothing is typed. Otherwise it types
   nothing and answers `failed not-at-prompt`; no terminal, or one that went away on the way, is `failed no-session`
   (see "The target must be exact"). Only a line that was typed starts the five minutes of point 4.
2. `restart`: restarts the lane's own `start_command` in the terminal, waits up to a minute for the harness
   at its prompt, then types the fixed `restart` text (`restarted`), all in the one pane found at the beginning.
   - `failed start-failed`: the lane has no `start_command`; or tmux refused the respawn and the pane is still there
     (nothing was started, nothing is waited for); or the harness was not at its prompt within the minute. A pane whose
     input is off, or whose window has `synchronize-panes` on, stays so through a restart, so it is restarted and then
     ends here.
   - `failed no-session`: there was no pane, or it went away before the respawn, and nothing was started; or it went away
     after the respawn, for example because the command exited at once.
   - `failed not-at-prompt`: the harness reached its prompt, and left it or was blocked before the typing.
3. A terminal that fails under it (tmux timeout, tmux gone) is answered `failed no-session`; the supervisor does
   not die holding the claim. A request id that is not `nudge-` and 24 hex digits is skipped and never used in a
   URL or a log line.
4. An unknown message key or message-set version is `unsupported` and nothing is typed. A lane that was
   typed to in the last five minutes is `coalesced`.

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

At the start of each request the supervisor asks tmux once for the target's session name and pane id. The session name
must be exactly SESSION, or the pane id exactly `%N`. Any other answer, or none, means there is no session: nothing is
typed, nothing is restarted, and a `resume` or a `restart` is answered `failed no-session`. Everything after that, the
checks, the restart, the wait for the prompt and the typing, goes to that one `%N`, and the name is not looked up again.
Before each of these steps the pane is asked for by its id; if it is gone, nothing is typed and the answer is
`failed no-session`, also when a restart was already carried out in it. (kittrial-5bb.755)

`start_command` is a list of one or more strings, or is left out (then a `restart` is `failed start-failed`). Anything
else is refused at start in the same way, by the lane's position.

## The config holds the credential

`nudge.json` (see `nudge.json.example`) holds the `nudges` credential's token. The program **refuses to
start** if the file is a symbolic link, is not a regular file, belongs to another user, or is readable by
its group or others (`chmod 600`). It never prints the token: not in a log line, not in an error. The file is opened without following a link and judged by `fstat` of that same open file. The token goes
only in the `Authorization` header to the configured server; a redirect is refused, never followed.

Get the credential from the account that owns the lane: make an agent for that account with the scope
`nudges` (and only that scope), granted the lane's project. The scope is never combined with another.

## Limits of this reference

It is tested with a fake terminal and on a private tmux server; the tmux adapter is a thin one (`display-message`, `capture-pane`,
`if-shell` with `send-keys`, `respawn-pane`); the target from the config is only looked up, and the pane id found is what it acts on. Check your harness's prompt pattern by hand before you trust it, as the wake
README says of its own command. One instance per lane set: it keeps no lock file.
