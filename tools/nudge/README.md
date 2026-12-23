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
   the pane is not in tmux copy or scroll mode and not dead. The check and the typing are one tmux `if-shell -F`
   command that prints which branch ran; if the pane turned blocked after the earlier look, nothing is typed. Otherwise it types
   nothing and answers `failed not-at-prompt`; no terminal at all is `failed no-session` (see "The target must be exact").
2. `restart`: restarts the lane's own `start_command` in the terminal, waits up to a minute for the harness
   at its prompt, then types the fixed `restart` text (`restarted`); no command or no prompt is
   `failed start-failed`. No terminal to restart is `failed no-session`, and nothing is started.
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

Before each look at the terminal, before typing and before a restart, the supervisor asks tmux for the target's session
name and pane id. The session name must be exactly SESSION, or the pane id exactly `%N`; it then acts by that pane id.
Any other answer, or none, means there is no session: nothing is typed, nothing is restarted, and a `resume` or a
`restart` is answered `failed no-session`. If the pane goes away after a restart was carried out, the answer is
`failed start-failed` when the harness never reached its prompt. (kittrial-5bb.755)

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
