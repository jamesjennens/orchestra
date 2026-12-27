# The lane nudge carrier (kittrial-5bb.415)

Slice 2 of `docs/design/LANE_NUDGE_DESIGN.md` (kittrial-5bb.409). A coordinator's request
(`POST /v1/projects/{pid}/nudges`, `docs/LANE_BOARD_DESIGN.md` section 12) asks that a fixed message reach a
stalled lane. A **carrier** carries it out: a program that can type into the lane's harness. This document is
the contract of a carrier, including the VS Code Bridge, which is not in this repository.

## The credential

An agent of the lane owner's account, with the scope `nudges` and no other. The scope grants one capability,
`nudge.carry`, which no role holds. It is refused combined with any other scope (agent creation, renewal and
worker credentials answer 422), and a stored credential that is mixed anyway holds nothing. It holds no
baseline read: with it every other route answers 403, and the dispatcher refuses it everywhere except the four
routes below. A stolen carrier credential can read the lane names and times of its own account's requests and
answer them: it cannot make a lane do anything, because the text is fixed.

## The four routes (credential only, none takes a project)

- `GET /v1/me/nudges`: the carrier's open requests (pending, or claimed by it) in the projects its agent is
  granted, for lanes whose only owner party is the carrier's own account, **while that account is still an enabled
  member (or superuser) of the project**: once it is removed the carrier lists nothing and a claim or outcome is a 404. Each item is exactly
  `{id, project, lane, message, message_set}`: never the reason, the note or the requester.
- `POST /v1/me/nudges/{id}/claim`: a two-minute lease. A claim that lapses makes the request pending again;
  another carrier's live claim is a 409. The requester is checked **now**: one who no longer coordinates the
  project has the request `cancelled` and the answer is `{claimed: false, state: "cancelled"}`; type nothing.
  Sent again with the same idempotency key, a claim is replayed only while this carrier still holds the lease;
  otherwise it is a 409 (claim again, with a new key).
- `POST /v1/me/nudges/{id}/outcome` with `{outcome, detail?}`, once: `delivered`, `restarted`, `failed` (with
  `detail` one of `not-at-prompt`, `no-session`, `start-failed`), `unsupported` or `coalesced`. A second
  outcome, an outcome after the request's fifteen minutes, an outcome for a request not claimed, and one from
  a carrier that does not hold the claim are refused (409 or 403).
- `POST /v1/me/carrier` with `{kind: "supervisor" | "bridge", lanes: [...]}` (at most 50 lane labels): the
  heartbeat. Poll no faster than every 30 seconds (the answer says `poll_seconds`).
  The server enforces a floor of 20 seconds per agent between accepted beats: a sooner one is answered `200` with
  the earlier answer (same `seen_at`), is not re-stamped, scans nothing and writes nothing, whatever its body
  (a malformed body is still refused). The 90-second window absorbs the wait; the time is kept in memory only.

Both claim and outcome are audited (`lanes.nudge.claim`, `lanes.nudge.outcome`); the heartbeat is not.

## The text

The server sends the key (`resume` or `restart`) and `message_set` (`nudge-messages-v1`). The carrier types
the line from its **own** copy of `nudge_messages.py`. A key or set it does not know is answered
`unsupported` and nothing is typed. Never type the requester's words, a reason or a note: the carrier never
receives them.

## When no carrier is there

A request nobody claimed ends after 15 minutes: `not-deliverable` (`no-carrier`) when no carrier that reaches
the lane was heard within 90 seconds (three polls) of that moment, `expired` (`unclaimed`) when one was. "Heard" is written on the request itself: each heartbeat
stamps every open request, before its own end, for a lane that carrier reaches while its account is an enabled
member of the project, and the request settles by that stamp alone (heard in the last 90 seconds before its
end). Nothing later can change it: a later heartbeat, the carrier's entry being cleaned up or evicted, or the
account leaving or being disabled after the end. A carrier first heard after the end says nothing about it. One claimed and never answered is `expired` (`unanswered`). The board's `nudge` field shows the state.

## The reference supervisor

`tools/nudge/supervisor.py` (README beside it): when a request goes on to terminal work (not `unsupported`, not
`coalesced`, not a `restart` with no `start_command`), finds the pane once, with the tmux server's pid and start time,
and checks, restarts and types in that pane on that server only. What it checks, and when:

- **before the send**, in separate tmux calls: the pane is not blocked, its foreground process is the lane's harness,
  and its last screen line is the prompt. This is an observation; the foreground and the prompt can change after it
  and are not checked again;
- **in the same tmux command as the send** (`if-shell -F`): the server is the one the pane was found on, and the pane
  is not blocked (`pane_in_mode`/`pane_dead`/`pane_input_off`/`pane_synchronized`: copy or scroll mode, a dead pane,
  input off, a window with `synchronize-panes` on);
- **the acknowledgement:** `delivered` only when that command printed that the typing branch ran, which says that tmux
  ran the `send-keys`, not that the harness read the line. A pane that turned blocked in between is
  `failed not-at-prompt`, one on a replaced server `failed no-session`; nothing is typed in either. A replacement
  server that got the old pid within the same second (the start time is in whole seconds) is not told apart.

The respawn of a `restart` runs only in the branch of the same server check. The coalescing five minutes count from
the typing. It never sends the token anywhere a redirect points, and refuses to start when its config (which holds
the token) is a symlink or readable by group or others.

Its sibling `tools/donewatch/` (kittrial-5bb.754, README beside it) is the reference DONE watch a PM runs: one
`sudo -n -u USER -- stat` per lane user per pass for any number of DONE and BLOCKED markers, with caps that refuse.

## Coordinator watch (kittrial-5bb.747)

A coordinator that stops at its prompt is woken by no one, and one whose session is gone is missed by no one. The
watch in `tools/nudge/coordinators.py` closes both gaps. It is a library with a reference wiring in
`tools/nudge/supervisor.py`; a host's own supervisor can call it. It is local: it adds no route, no outcome and no
heartbeat entry, and the server cannot ask for its text. It never reads a task or the board.

It types `COORDINATOR_TEXTS['intake']` and one Enter when a dated item in the coordinator's own files has passed, no
intake has been logged since then or within the last hour, no nudge was sent within the last hour, and the pane is the
enrolled one, at an empty input box (a grey suggestion counts as empty). Before each key its intent is on disk, and
the pane is looked at again after that write. It never presses Enter twice and never clears a box. It reports
`down (no-pane|identity-changed|no-process)` once per episode and every six hours.

What became of a nudge is stored as not yet said, then said, then marked as said. A watch that dies in between leaves the
line to the next one, so after a crash a line can come twice, but none is lost.

A nudge that nothing lets through is not silent either: when every attempt for a due item has been held for an hour, counted
from the first hold, because the pane is busy, blocked (copy mode, input off), too narrow, or in use by a person, or
changed between two looks, or was not the bound one at a look before the text, it says
`nudge-held <busy|blocked|narrow-pane|human-active|guard|box-changed|identity-changed>`, once and then every six hours, until a nudge is submitted or the
item is no longer due. An attempt that ends in any other way starts that hour again.

What the pane shows is judged by `tools/nudge/pane_classifier.py`, pinned to captures of Claude Code 2.1.357. Any
screen it does not know is `unknown`, and nothing is typed there. A box is empty only when it is whole: two equal rules as
wide as any on the screen, with all corners and sides or none, and nothing near it that looks like a running turn. A
prompt sign drawn grey is a running turn (`busy`), whatever stands around the box; only a dialog comes before it.

### Two ordinary screens that are not nudged

This is by design: the watch cannot tell these two screens from ones it must not type into, so it types nothing until
the screen changes:

- One of the last three filled rows above the box looks like a spinner, and no line of a finished turn
  (`✻ ... for Ns · done`) is below it. A reply that ends in `● Reading 1 file…`, `* item` or `· note` does that. A
  footer row below the box that looks like a spinner does it too, and no line of a finished turn changes that.
- The pane still shows an older rule with a prompt right under it, for example the box of an earlier session.

The report says `classifier-unknown` once an item is due, not before: at the first attempt to nudge, and then every six
hours while it lasts. `last_outcome` in the status file is then `unknown`. It is not a `nudge-held`. To end it, change what
the pane shows. An older box must scroll off the visible pane, for example with `/clear`: a short reply that leaves it in
view changes nothing. Running the intake yourself settles the item that is due, but the next one meets the same screen.

**What is left:**

- **R1.** A human keystroke can still land between the last whole-box capture and the Enter, because no harness offers a
  conditional edit of its own buffer. The PM accepted this. A dialog that the harness opens in that time gets no Enter
  once it is drawn; one that isn't drawn yet at that moment can still get it. The time is kept small by:

  | Mitigation | Test in `tests/test_coordinator_watch_747.py` |
  |---|---|
  | every key goes to the bound pane id | `TmuxTypingTests` (the guard), `SequenceTests` (a nudge into an empty box) |
  | the guard is in the same tmux command, and checks the pane and the harness | `TmuxTypingTests` (any one difference, both keys) |
  | the whole box is read again after the durable intent, right before Enter | `CompareTests`, `SequenceTests` (a change before enter) |
  | Enter goes only while the row with the prompt sign and exactly our line is on the screen, asked in the same tmux command | `TmuxTypingTests` (Enter goes only while the row is on the screen, a dialog after the last look) |
  | nothing is typed within 10 s of a client's activity | `SequenceTests` (nobody is typed under) |
  | any difference: no Enter, `NOT-SUBMITTED`, the text stays in the box | `SequenceTests` (a change before enter, what became of the Enter) |

- **R2.** The lock excludes only programs that take it. Until the host's other typers take the same file, they are not
  stopped.
- **R3.** A suspend or a clock step holds nudges back for an hour.
- **R4.** The identity is the pane's process and the name of the program in front, not one launch: the same harness
  started again inside a surviving shell counts as the same coordinator. tmux may show a version number as the name of a
  harness that was started from a versioned path: look at the real pane (`#{pane_current_command}`) before `--enroll`.
  After an update that name changes, and the coordinator is reported as `down` until its `harness` in the config is the
  new name and it is enrolled again.
- **R5.** With coordinators configured, a lane request holds the lock while it is claimed and carried (a restart waits up
  to a minute). A tick that meets it says `lock-busy` and tries again at the next pass.
- **R6.** A nudge counts as submitted when the line has appeared in the transcript once more, also while the harness is
  already at work on it (`busy` in the status file). If the transcript scrolled the line away within ten seconds, the
  result is `submit-unconfirmed` and the items stay open, so without an intake line the coordinator can be nudged again
  after the hour.
- **R7.** All coordinators share one state file of at most 1 MiB. Very large files of one coordinator can fill it and stop
  the nudges of all. It is reported (`state-write-failed`).

## The VS Code Bridge (a contract, not code)

A Bridge is a carrier of kind `bridge`. It must: hold a `nudges` credential of the account that runs the
window; send the heartbeat with the lanes it drives; poll `GET /v1/me/nudges`; claim a request for a lane it
drives; type the fixed text for the key into the agent window through its own interface (never a command,
never a file, never anything else) only when the agent is waiting for input; answer with one outcome; answer
`unsupported` for a key or `message_set` it does not know; and never read tasks. Any change to the Bridge is
its own task in its own repository.
