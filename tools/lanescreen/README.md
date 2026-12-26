# lane-screen: what a lane's terminal shows

`lane-screen` answers one question for a tool that looks at a lane's terminal: what is the harness doing right now?
It reads the tmux pane and nothing else. It types nothing, starts nothing again, needs no new permission, writes no
file, and never prints the text that waits in the input box (only how many characters it shows).

```
lane-screen =SESSION: --harness claude [-L SOCKET] [--process NAME] [--json]
```

Run it as the lane's user, against that user's own tmux server (`-L` names it). The target is exact: `=SESSION:` or a
`%N` pane id. `--process` is the name tmux shows as the pane's current command, if it is not the harness's name; a
shell is never enough by its name (see below).
In Python, `screen_state.classify(terminal, setting)` gives the same answer as `Classification(state, line, detail)`;
`terminal` is a `Terminal` of `tools/nudge/supervisor.py`, of which it calls only the read methods (`exists`,
`blocked`, `blocked_detail`, `foreground`, `foreground_group`, `styled_screen`).

## States and exit codes

| exit | state | meaning |
|---|---|---|
| 0 | `AT_PROMPT` | at its prompt, and the input box is empty (a grey suggestion counts as empty) |
| 12 | `AT_PROMPT typed chars=N` | at its prompt, with N characters of text in the box (or a line in shell mode) |
| 10 | `WORKING` | a turn runs (`detail` may say `typed chars=N` or `queued`) |
| 11 | `BACKGROUND` | at its prompt, but a run of its own still goes: `detail` names it, `shell`, `monitor` or `agent` (also for `2 shells`: the word without the s) |
| 20 | `DIALOG` | a dialog asks: a permission, the model's own question, the trust question. `line` is its last row |
| 21 | `INPUT_PAUSED` | not produced yet: no harness that shows it is confirmed |
| 22 | `UNAVAILABLE` | not produced yet: no harness that shows it is confirmed |
| 30 | `PANE_BLOCKED dead` / `mode` | keys would not reach the program: a dead pane, or copy mode, input off, synchronized panes |
| 31 | `NO_PANE` | there is no such session or pane |
| 40 | `UNKNOWN reason` | nothing recognised; never read it as `AT_PROMPT` |
| 50 | `TMUX_FAILED` | tmux could not be run, timed out or answered an error |
| 2 | | usage |

**Every code but 0 means: do not type.** `--json` prints `{"state", "detail", "line", "exit"}` instead of the line.

The reasons of `UNKNOWN`: `unconfirmed` (a harness whose screens were not recorded: Codex and agy for now),
`not-harness` (another program is in the foreground, or the harness under a start script cannot be found), `no-style` (the terminal gave no escapes), `cut` (the footer
was cut off with `…`), `narrow` (a pane narrower than 40 columns, the narrowest recorded), `footer`, `box`, `no-box`
(a footer, box or layout not recognised), `conflict` (two signs disagree), `blank`.

## Is the harness in the foreground?

tmux names the pane's current command. If that is the harness (`claude`), it is in the foreground. Many lanes are
started by a script, so the pane's command is a shell (`sh`, `bash`, `dash`, `zsh`) and the harness runs as its child.
Then the harness counts only if a process of the pane's **foreground process group** is Claude Code: named `claude`,
or named by a version number (three numbers with dots, as newer versions name their process) **and** with its program
file in a folder `claude/versions/`. A name that only looks like a version is not enough. The same is checked when the
pane's command itself is a version number.

Only the pane's own process and its descendants are read, and of them only `/proc/PID/stat` (the name and the process
groups) and the link `/proc/PID/exe` (the program file): never a command line or an environment, which can hold a
secret. A shell whose harness has ended reads `UNKNOWN not-harness`, and so does anything that cannot be read. Without
`/proc` (not Linux) only the name `claude` counts.

## How it reads Claude Code

Only three places decide, and every state needs a positive sign there:

- the **box**: the rows between the last two full-width `─` rules. It starts with `❯` and a no-break space (`!` in
  shell mode). Text that is not dim is typed; dim text is a suggestion or a hint. The `❯` itself is dim while a turn
  runs, also when typing has taken `esc to interrupt` out of the footer.
- the **footer**: the rows under the lower rule. The row that decides starts with the permission mode
  (`⏸ manual mode on`, `⏵⏵ accept edits on`, `⏸ plan mode on`, `⏵⏵ auto mode on`, `⏵⏵ bypass permissions on`,
  `! for shell mode`); a custom status line stands above it and never decides. `esc to interrupt` is WORKING.
  `↓ to manage`, a count (`1 shell`, `2 shells`, `1 monitor`, `2 monitors`, or several joined by `, ` as in
  `2 shells, 2 monitors`), or the agent panel under the footer (`● main` and one row per agent) is BACKGROUND. A count
  whose word does not fit it (`2 shell`, `1 shells`) and any other segment is UNKNOWN.
- the **last row of a dialog**, judged before the box: a dialog's options can stand between two full rules.

Text further up (the model's answer, a "1 shell still running" line at the end of a turn) never decides.

## What it cannot know

- Whether the task is done: at the prompt is not finished. A lane at its prompt with an open task is the watcher's
  report, never this command's.
- Whether a background run is stuck: the screen does not show its output. A caller can report BACKGROUND held for
  hours with an unchanged screen.
- Whose text is in the box, or whether text typed while WORKING will be sent as a queued message.
- An expired login on an idle lane, which shows nothing until something is sent.
- A footer, box or dialog it has not seen: a new version that moved a sign reads UNKNOWN, never AT_PROMPT.
- A pane too narrow for its footer: at 40 columns Claude Code already drops hints without a `…`.

## Recording a new version

1. Start the new harness on a tmux server of your own (`tmux -L NAME new-session -d -s rec -x 120 -y 40`), in an
   empty folder, with neutral prompts. Never record a lane's pane.
2. Capture each screen with `tmux -L NAME capture-pane -p -e -t '=rec:' > NAME.ansi`: at the prompt in each
   permission mode (bypass mode needs a start flag: only on a private session in an empty folder, ended right after), with a suggestion, with typed text (one line, several, a long one that wraps), WORKING (also with
   typed text, a queued message and a foreground tool), a turn stopped with Esc, each dialog, a background shell,
   agent and monitor (one and two of each), a custom status line, and at 60 and 40 columns. Start the harness by a
   small shell script, as lanes are, and check the answer once more after the harness has ended under it.
3. Replace user names, home and task paths, the plan name and account notices (also offers of credits); then read every file yourself.
   `tests/test_lanescreen.py` also looks through every fixture for a home path, an account, a plan name and an
   address.
4. Put the files in `tests/fixtures/lanescreen/` with their expected states in `EXPECTED`, run
   `python3 -m unittest tests.test_lanescreen` and `python3 tests/lanescreen_mutants.py OUTDIR`. A moved sign shows as
   a failing fixture; change the signs in `screen_state.py` only for what was recorded.
