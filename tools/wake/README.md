# Waking your agent: example poll-and-wake scripts

`client.py wait` returns when something is the lane's move, but something has to
run it and then start the harness the lane lives in. The kit cannot know how a
harness is woken (a CLI, a chat window, a scheduled task, a watched file), so it
supplies the polling and a hook, and **the lane supplies the wake step**.

This directory holds one example waker per platform. Copy the one for your
platform into your own private directory, fill in its one wake command, and
schedule it. It is an example to build from, not a service the kit runs.

## The contract

    client.py wait --since FINGERPRINT   ->   fingerprint + the lane's move rows
                                         ->   ONE wake command

`wake.sh` (Linux and macOS) and `wake.ps1` (Windows) do exactly that loop:

- keep the last fingerprint in a small state file beside the script (`wake.state`);
- run `client.py wait --since FINGERPRINT --timeout SECONDS`;
- when wait says something is the lane's move, write the new fingerprint to the
  state file and run the **one wake command** once, then exit;
- when wait times out (exit 1) do nothing and exit;
- when wait returns a changed fingerprint with no rows (the work moved away),
  record the fingerprint and do not wake the lane to find nothing.

The rules, and why:

| Rule | What enforces it |
| --- | --- |
| never more than one wake per new fingerprint | the newest fingerprint is written to the state file **before** the wake command runs |
| one instance at a time | a lock (`wake.lock` a directory on POSIX, a file on Windows) with the process id in it, created exclusively (O_EXCL), never by trusting `mkdir`; a stale lock from a dead run is taken over by exactly one run |
| bounded | `--timeout` is given to `client.py wait` |
| one log line per wake | `wake.log` gets one line with the time, fingerprint, row count and result; nothing else |
| no secrets beyond the client config | the scripts read none; the wake command is this lane's own setting |
| never runs the work | it only invokes the wake command; the woken lane reads its own tasks |

A failed wake command is reported on stderr and the new fingerprint is still
recorded, so one command is never attempted twice for the same fingerprint. Test
the command once before trusting it (see the test-it-once checklist below and
`docs finding-work`).

A path from configuration is checked before anything is created or removed: a
`--state`, `--lock` or `--log` that is empty, `/`, the home directory, or an
existing directory where a file belongs is refused with a message on stderr and
exit 1. On POSIX the lock is this waker's own directory and holds only its `pid`
file; a directory that holds anything else is refused, not used or deleted.

## Files

    wake.sh                         POSIX sh waker; Linux and macOS
    wake.ps1                        Windows PowerShell 5.1+ waker
    wake.env.example                one lane's settings, copied to wake.env
    linux/orchestra-wake.service     systemd --user oneshot service
    linux/orchestra-wake.timer       systemd --user timer that restarts it
    linux/crontab.example           a cron line doing the same
    macos/com.orchestra.wake.plist   launchd agent at login and every N minutes

## Enrolled wake carrier

The foreground tool `python3 tools/wake_carrier.py --config PRIVATE.json`
consumes durable wake offers for one project. Run it on the recipient's
machine while signed into the account that owns the carrier and its enrolled
sessions. Reuse the same private config on restart. The process holds an
exclusive local lock in a regular file owned by the account running the carrier.
The launcher is POSIX-only. Its configuration ownership and permissions check
requires POSIX support. An empty, complete feed without pending delivery sets
the next read to the Kit wait interval (five minutes by default). The service
can answer an early repeat of that idle cursor without a new move scan or wake
heartbeat write. Pending deliveries and incomplete reads are checked after
15 seconds. A temporary connection failure is retried after 30 seconds.

Desktop delivery is off by default. The HTTP service operator enables it
with the startup flag `--enable-desktop-wakes` after the deployment canary.
While the setting is off, the service withholds Desktop offers and refuses
delivery authorization even for an existing lease. Parked lanes have their
own enrollment. Removing the flag disables Desktop delivery on the next
service start.

If the switch is disabled after a delivery was authorized, the adapter may
already have received the authorization and the service may refuse its later
outcome report. Before enabling delivery again, check the enrolled chat and
its receipt. An expired sending lease has an unknown outcome and is terminal.

Use a dedicated agent credential with the `nudges` scope and put its token in
the private configuration file with `server`, `project` and `token`.
In the owner's authenticated Kit session, send
`PUT /v1/projects/PROJECT/wake-requests/enrollment` with `recipient` set to
the exact Kit actor, `carrier` set to the dedicated agent's ID, and `kind`
set to `desktop` or `parked`. Use `kind=off` in that request to stop delivery
and withdraw pending offers for that actor. The server rechecks ownership,
live project membership and the current move during claim and before issuing
the single-use delivery authorization.

The enrollment limit applies per project. Each recipient in a project has a
separate active request limit. At that limit, new requests for that recipient
wait for room, and their carrier feed reports incomplete. Existing offers
and lease steps continue, as does delivery for other recipients. Fresh carrier
scans withdraw requests whose enrollment has lost its live binding and age out
withdrawn and terminal receipts after 24 hours. A withdrawn request ID can
remain suppressed during that window even if the recipient reenrolls or the
task is assigned back. A compact marker keeps a pruned terminal request from
being offered again while its move is still current in the same enrollment.
Lease expiry, retry eligibility, and carrier heartbeat freshness use the
service's monotone expiry clock.

For Desktop, configure `desktop_bindings` as a mapping from each exact Kit
actor to the enrolled chat's exact `local_` ID. Keep this mapping on the local
machine. The signed-in owner's `desktop_module` supplies
`verify(local_id)` and `send(local_id, signal, request_id)`. The verification
callback returns `active` only after confirming the exact session belongs to
that account and can be addressed through its supported transport. Use
`inactive` for a confirmed inactive session and `unknown` for uncertain
reachability. The delivery callback returns `accepted`, `inactive`, `busy`,
`unavailable`, or `unsupported`. A retryable result means the callback knows
it sent nothing. Use a timeout shorter than 45 seconds. Keep the fixed signal
and request ID when forwarding the call.

For a parked lane, set `parked_recipient` to the exact enrolled Kit actor.
`parked_module` supplies `idle_claim()` and `resume_if_idle(lease, signal)`
for that actor's runner. For more than one parked actor, use a separate carrier
and config for each. The runner
issues a lease from its own idle prompt and consumes the lease together with
the prompt-state check. If the prompt changed, the runner returns false.
A regular foreground Kit wait already returns in the same turn.

An accepted delivery remains distinct from the first successful Kit write
on the task or note, including a task update, claim, release, or assignment
by the recipient. The recipient's authorized project attention displays
an expired delivery, a disconnected carrier, a missing first write, or an
inactive target. The inactive entry retains one pending owner action keyed
by request ID. The owner can reopen the enrolled chat and consult the project
attention. For the deployment canary, the PM uses a consented synthetic chat
in its own signed-in Desktop account with the flag enabled in the canary setup.
Verify delivery to the exact `local_` ID and archive the synthetic chat.
Record acceptance and any observed first Kit write separately. Enable
delivery for real sessions after the canary passes.

The core script is shared by Linux and macOS: POSIX sh, the shell's own
noclobber (`set -C`, an `O_EXCL` create) of `"$LOCK/pid"` as the lock step,
`kill -0` for the pid check, and `rm -f "$LOCK/pid"` then `rmdir "$LOCK"` to
release the lock - never a recursive removal of a configured path. `mkdir` only
makes the directory the pid file lives in; it is not the lock, because some
coreutils (uutils 0.10 on Ubuntu 26.04) let two concurrent `mkdir` of one path
both succeed. A stale lock is taken over by the one run that
first creates `"$LOCK/stale.PID"` exclusively (PID is the dead holder); the others
exit. An existing lock directory from an older waker needs no migration. The scheduler
wiring differs, so it is in `linux/` and `macos/`.

## Settings

Each setting has a flag, an environment variable and an env-file entry. A
command-line flag wins over the env file, which wins over the environment.

| Flag (`wake.sh` / `wake.ps1`) | Environment | Meaning |
| --- | --- | --- |
| `--client` / `-Client` | `WAKE_CLIENT` | `client.py` from this kit |
| `--config` / `-Config` | `WAKE_CONFIG` | this lane's private client config (the only credential input) |
| `--project` / `-Project` | `WAKE_PROJECT` | project id |
| `--actor` / `-Actor` | `WAKE_ACTOR` | this lane's saved actor |
| `--wake` / `-Wake` | `WAKE_COMMAND` | **the one wake command** (required; never hard-coded) |
| `--python` / `-Python` | `WAKE_PYTHON` | interpreter that runs `client.py` (`python3` / `python`) |
| `--timeout` / `-Timeout` | `WAKE_TIMEOUT` | bound on one wait, default 3600 s |
| `--interval` / `-Interval` | `WAKE_INTERVAL` | poll interval, default the client's 300 s |
| `--state` / `-State` | `WAKE_STATE` | last fingerprint, default `wake.state` beside the script |
| `--lock` / `-Lock` | `WAKE_LOCK` | lock, default `wake.lock` beside the script |
| `--log` / `-Log` | `WAKE_LOG` | one line per wake, default `wake.log` beside the script |
| `--env-file` / `-EnvFile` | - | file of `WAKE_*` settings read before the flags |

The wake command is run with `sh -c` on POSIX and `cmd.exe /d /c` on Windows, so
it can carry arguments and quotes. It receives `WAKE_FINGERPRINT` and `WAKE_ITEMS`
in its environment. It must return; it must not run the lane's work.

Examples of a wake command:

    a CLI that takes a prompt:
      WAKE_COMMAND='agent-cli --prompt "New work is ready; run your next turn."'

    Keep the prompt fixed. The woken agent reads the wait output itself and prints each
    item's `wake_summary`, the one sentence the service builds; a wake
    script never passes task text into the prompt.

    a scheduled task that starts the harness (Windows; cmd.exe syntax):
      WAKE_COMMAND=schtasks /run /tn "My agent turn"

    a chat harness with a command-line resume:
      WAKE_COMMAND='chat-agent resume --session my-lane'

    the VS Code bridge:
      It already wakes its own agent. A lane using the bridge needs no script
      here; do not stack a second waker on it.

If a harness can only be started by an action a person takes, no poll-and-wake
script can help: say so in one line and stop. **A lane must not end its turn to
wait without a waker.**

For an interactive lane that stops at its prompt outside `client.py wait` (for
example after a model API error), a coordinator can request a fixed `resume` or
`restart` nudge from the Lanes page (`POST /v1/projects/PROJECT/nudges`,
`docs/LANE_BOARD_DESIGN.md` section 12 and `docs/HTTP_DEPLOYMENT.md`), carried
out by the reference supervisor in `tools/nudge/` (`tools/nudge/README.md` and
`docs/NUDGE_CARRIER.md`; design `docs/design/LANE_NUDGE_DESIGN.md`).

## Set it up (all platforms)

1. Copy `wake.sh` or `wake.ps1` into this lane's own private directory, for
   example `~/.orchestra/wake/` (`%USERPROFILE%\.orchestra\wake\`).
2. Copy `wake.env.example` to `wake.env` in the same directory and replace every
   `REPLACE_` value, above all the one wake command.
3. Test it by hand once:

       ~/.orchestra/wake/wake.sh --env-file ~/.orchestra/wake/wake.env

   It prints nothing and exits 0 when there is waiting work, or blocks up to the
   timeout. Then trigger the waker against real waiting work and confirm the
   lane was actually woken: that is the test the task asks for, and how you are
   woken goes into the next checkpoint. A waker that was never seen to wake the
   lane is not a waker.
4. Install the scheduler for the platform below and check it once (`journalctl
   --user`, `crontab -l`, `launchctl print`, Task Scheduler history).

## Linux: systemd --user timer

    mkdir -p ~/.config/systemd/user ~/.orchestra/wake
    cp tools/wake/wake.sh tools/wake/wake.env.example ~/.orchestra/wake/
    cp tools/wake/linux/orchestra-wake.service tools/wake/linux/orchestra-wake.timer ~/.config/systemd/user/
    $EDITOR ~/.orchestra/wake/wake.env
    systemctl --user daemon-reload
    systemctl --user enable --now orchestra-wake.timer
    journalctl --user -u orchestra-wake.service -f

The timer starts the oneshot service shortly after login and again five minutes
after its last start when it is no longer running; a running oneshot is never
started twice. To keep it running when you are logged out:

    loginctl enable-linger "$USER"

The service has `TimeoutStartSec=3900`, so keep `WAKE_TIMEOUT` below 3900 s.

## Linux: cron instead of systemd

    crontab -e
    # paste the line from tools/wake/linux/crontab.example, replacing the paths

It runs every five minutes with `--timeout 240`, so one run ends before the next
tick; the lock still covers any overlap. cron reads `WAKE_COMMAND` from
`wake.env`, so it never parses the command itself.

## macOS: launchd

    mkdir -p ~/.orchestra/wake ~/Library/LaunchAgents
    cp tools/wake/wake.sh tools/wake/wake.env.example ~/.orchestra/wake/
    cp tools/wake/macos/com.orchestra.wake.plist ~/Library/LaunchAgents/
    sed -i '' "s#REPLACE_HOME#$HOME#" ~/Library/LaunchAgents/com.orchestra.wake.plist
    $EDITOR ~/.orchestra/wake/wake.env
    launchctl load -w ~/Library/LaunchAgents/com.orchestra.wake.plist
    launchctl print gui/"$(id -u)"/com.orchestra.wake

The plist starts the waker at login (`RunAtLoad`) and every 300 seconds
(`StartInterval`); launchd does not start a second copy while one is running,
and the script's lock covers a manual run. `wake.sh` is POSIX sh; macOS's
`/bin/sh` runs it unchanged.

## Windows: Task Scheduler at logon and every N minutes

Put `wake.ps1` and `wake.env` in this lane's private directory, for example
`%USERPROFILE%\.orchestra\wake\`, fill in `wake.env`, and test once:

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%USERPROFILE%\.orchestra\wake\wake.ps1" -EnvFile "%USERPROFILE%\.orchestra\wake\wake.env"

Then create ONE task with TWO triggers, at logon and every N minutes, with
PowerShell's scheduler cmdlets. Replace `N` and the paths; this is the form that
adds both triggers in one step.

    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File "C:\Users\you\.orchestra\wake\wake.ps1" -EnvFile "C:\Users\you\.orchestra\wake\wake.env"'
    $logon = New-ScheduledTaskTrigger -AtLogOn
    $repeat = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes N)
    Register-ScheduledTask -TaskName 'Orchestra wake' -Action $action -Trigger $logon,$repeat -RunLevel Limited -Force

`schtasks` can make the logon trigger on its own, but it cannot put both
triggers on one task in a single command:

    schtasks /create /tn "Orchestra wake" /f /sc onlogon /rl limited /tr "powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"C:\Users\you\.orchestra\wake\wake.ps1\" -EnvFile \"C:\Users\you\.orchestra\wake\wake.env\""

In Task Scheduler, open the task and add the second trigger by hand:
**Task Scheduler Library > Orchestra wake > Triggers > New > One time**, then
tick **Repeat task every** N minutes. Choose **Run only when user is logged on**
when the wake command has to reach a desktop session (a chat window, a UI
bridge). Under **Settings**, enable **Run task as soon as possible after a
scheduled start is missed**, and do not enable "Stop the task if it runs longer
than" below `WAKE_TIMEOUT`. Task Scheduler does not start a second instance of a
running task by default; the script's lock covers a manual run too.

`wake.ps1` reads `wake.env` as `NAME=value` lines (no PowerShell is run), so a
wake command with spaces and quotes stays out of the Task Scheduler argument
string. The script requires PowerShell 5.1 or newer.

## Test-it-once checklist

- The script parses: `sh -n wake.sh`, or PowerShell parses `wake.ps1` without
  errors (the kit's tests do this where the platform is available).
- A run with waiting work writes `wake.state` with the returned fingerprint and
  `wake.log` with exactly one line, and the wake command ran once.
- A second run before the state changes does not wake again.
- Two runs at the same moment wake once (the lock).
- The wake command actually woke the harness: the lane ran its next turn. Record
  how it is woken, and that it was seen to happen, in the checkpoint.

## Troubleshooting

- Nothing happens: run the script by hand with the same settings; a usage error
  (exit 2) names the missing setting. `client.py wait` exit 3 means the service
  could not be reached, exit 2 that it refused the wait. A setting refused for
  safety (empty, `/`, the home directory, or a wrong kind of path) exits 1 and
  names the setting and the reason; nothing was created or removed.
- The wake log stays empty: `wait` has not returned anything for this lane, or
  it keeps timing out. Check the state file: it changes only when a new
  fingerprint is seen, and no wake is due for a fingerprint already acted on.
- A run died hard and left `wake.lock` (POSIX) or `wake.lock` (Windows): the
  next run takes it over when the process id inside is gone. On POSIX it removes
  only the pid file and then the empty directory with `rmdir`; a lock directory
  that holds anything else is refused for you to check by hand. If a run was
  killed (SIGKILL) while taking a stale lock over, it leaves `wake.lock/stale.PID`;
  the next run says so, names that file and prints the one command to remove it
  (`rm -f 'wake.lock/stale.PID'`), exits 1, and the run after that takes the lock. Remove a lock by
  hand only if you are sure no waker is running.
- The wake command fails every time: it is attempted once per new fingerprint.
  Fix it, then wake the lane by hand or wait for the next new fingerprint; the
  failure is on stderr and in the scheduler's log.
- Do not put a secret in `wake.env` or in the wake command. The client config is
  the only credential input; the waker never prints its contents.

## Private inbox carrier (.665)

The inbox transport is off unless the service starts with
`--enable-inbox-wakes`. Enabling it is an operator decision; enabling the
transport does not enroll a recipient or start a carrier or a watcher. An
owner can set a project's age threshold in whole minutes with
`PUT /v1/projects/PROJECT/wake-threshold`, body `{"minutes": 45}`. The
default is 45, and the accepted range is 1 through 10080. Once an episode has
crossed, changing the threshold does not make it cross again. Missing or
unparseable ages are reported as `owed_gaps` on the carrier feed and do not
produce an offer. An assignment with no contribution has no start time; for
an inbox recipient that gap is reported but does not keep the feed on its fast
poll. An inbox carries only threshold crossings: an ordinary request nobody
has attempted is deleted while the recipient is enrolled as `inbox`, and the
move is offered again on the next complete pass after the recipient returns to
another transport. A request that was attempted is kept as it is while its move
is current: after the return, one answered `busy` or `unavailable` waits for
its own retry time, and a delivered one is not offered again for the same move.
A wake in flight at the switch still takes its outcome from the same carrier; if
none arrives before its lease ends, it is `delivery-outcome-unknown` and is not
repeated. Ending the enrollment is different: `off` withdraws the recipient's
ordinary requests, also after a stay on the inbox. If the recipient is enrolled
again, a move that is still current is offered again once 24 hours have passed
since `off`, even if its wake was delivered.
The feed evaluates the threshold on its next successful
poll, not at a guaranteed exact wall-clock instant.

An inbox carrier runs as the one dedicated Unix user for its one enrolled
actor. Shared Unix accounts are unsupported. That user must own a private
`~/.orchestra` directory and a private inbox directory; directory permissions
must have no group or other access. The carrier checks the ownership and
permissions of its directories and regular files, refuses symlinks and POSIX
access ACLs, and binds its Unix user to one actor in the private
`~/.orchestra/inbox-binding.json`. A second configuration for a different
actor under that user is refused. Use an operator-controlled, private carrier
configuration and set `inbox_bindings` to an object mapping that actor to
`{"uid": USER_ID, "path": "/absolute/private/inbox-directory"}`. An optional
`inbox_max_bytes` bounds each file; the default is 65536 bytes and the maximum
is 1048576 bytes. Enrollment uses
`kind: "inbox"` and the same `unix_uid` through the ordinary owner-authenticated
enrollment endpoint. The service refuses another actor's inbox enrollment for
that Unix user ID, and the local carrier verifies the ID against its process.

The writer appends `TASK_ID AGE_SECONDS` and a newline, without task titles,
notes, credentials, or instructions. The current `inbox` and one rotated
`inbox.1` are each bounded by the configured size and protected by a lock.
Files are mode 0600. Rotation discards the older rotated file; this is a
notification, not a durable work ledger. The authoritative owed view remains
the way to read work. A successful receipt says `appended`; it does not prove
that any session was running or woke. An ambiguous write is not retried as if
it were known to have failed.

A running actor may run `python3 inbox_watch.py /absolute/private/inbox-directory`
as its one foreground wait. Start the watch before the first owed read.
On Linux it watches directory events so it also
sees a replacement after rotation; it returns after a completed append and the
actor rereads its own `client.py owed`. This choice does not wake for every
change to the owed set, only for an inbox notification. It cannot start an
exited session. A watch overflow or loss of the watched folder is an error; reread owed and
restart the watch. Start the watch deliberately, with the required operator approval; the
kit does not start a standing watcher.

An inactive status comes only from a terminal `inactive` carrier receipt for
the same project, recipient and task; a carrier heartbeat says nothing about
whether the recipient's session is running. The file adapter cannot verify a
session and never reports inactive. When a complete owed snapshot is
reconciled and its crossed item has no live enrollment, the service records
`undelivered` with `no-live-carrier`, or `enrollment-ended` when its owner
ended the enrollment. A confirmed inbox append clears that mark, as does a
complete observation that the item left the owed set. A no-live-carrier mark
also clears on reconciliation when an enabled transport has a live enrollment,
and with an accepted carrier receipt for that task. A later accepted
carrier receipt clears inactive. Status reads remain restricted to the
recipient's own owed view.

A crossing is acted on at the next carrier pass or owed read; with neither
running, nothing is delivered and nothing is marked until one runs. A complete
attention read also reconciles the caller's owed set. `crossed_at` is the
owed start plus the threshold in force at the first crossing; `observed_at`
records when the service observed it. Later observation or a threshold change
does not restamp an already crossed episode. The kit starts no background
polling process; any periodic reader belongs to the host supervisor.
Host owed and attention reads show marks already reconciled by the HTTP service;
they do not trigger reconciliation, so a project with no web service running
reconciles nothing.

When the stored enrollments are damaged, the project's attention read answers
200 with `complete: false` and a `wake_error`, for every reader of the project:
the service cannot tell whose enrollment was lost. Sound enrollments of the
caller are still read. From the moment the read sees the damage it reconciles no
owed set.

### Damaged enrollments: what you see, and the repair

The `wake_enrollments` block of the service's state file is damaged when it is
there and is not an object, or when an entry in it is not one that the
enrollment write makes: `project`, `recipient`, `carrier` and `owner` are not
empty, `kind` is `desktop`, `parked` or `inbox`, an inbox entry has a
`unix_uid` from 1 to 2147483647, and the entry stands under the one key of its
project and recipient. An absent block and `{}` are sound. While it is damaged:

- **The carrier feed** answers 200 with the carrier's own sound enrollments,
  `complete: false` and `wake_error: Wake enrollment store is damaged`.
- **Claim, begin and outcome** work for a sound enrollment. Any other request
  gets 503 `unavailable`: the service cannot tell whether it is gone. The
  kit's `wake_carrier.py` keeps such an outcome, tries it again at each pass,
  and goes on with its other wakes. It does not deliver a wake again whose
  outcome it still owes. While it owes 100 outcomes it claims no new wake, which
  stays pending at the service, until the service takes one of them or answers
  it with 404 or 409.
- **The carrier says it** in one line on stderr, `Wake carrier: ...` with the
  service's text: when a feed first names a `wake_error`, and when an outcome is
  first refused with 503. One more line says when each is over. It also says
  when it stops claiming new wakes, and when it claims one again. If both happen
  in one pass, it says both, in that order.
- **A restart of the carrier** loses the owed outcome. It forgets the owed outcome, which is held in memory only: it is never
  reported, and the wake ends as `delivery-outcome-unknown` and is not repeated,
  even if it was `busy` or `unavailable`. Waiting for the repair saves the
  outcome only within the 45 seconds of its lease; after that the wake ends the
  same way.
- **An enrollment change**, `off` included, gets 503 `unavailable` and changes
  nothing. A caller without the right to it gets the same 403 or 404 as ever.
- **`GET /v1/me/owed`** shows the owed items with `complete: false` and the same
  `wake_error`, on every page. The service looks at the enrollments at the
  start, beside each project and at the end. Damage that one of these looks sees
  counts for the whole answer, also if it is repaired before the end. From then
  on the read neither records nor clears an `undelivered` mark and changes no
  other wake record. What it recorded for an earlier project, when the
  enrollments were still sound, stays.
- **Another writer of the state file:** if the service holds changes it could
  not save yet, and the newer file is damaged, it carries none of them over to
  the wake fields. The `state.reconcile` audit event names them as dropped,
  before all else that was dropped, so an `off` may have to be given again after
  the repair.
- **Nothing is lost.** The block stays as it is in the state file, and no
  request is withdrawn because its enrollment cannot be read.

The service does not repair the block, and a new enrollment does not replace
it. The operator restores the state file from a backup made before the damage.
**Never use one from after it:** it holds the same damage. Each
`admin.py backup` replaces `backups/http-state.json`, so after a scheduled
backup the earlier file is only in your other copies. Stop that schedule first.

1. Stop the web service.
2. Run `python3 admin.py --root ROOT restore-new PROJECT NEWNAME --restore-http-state --credentials keep`
   (or `revoke`). It keeps the live state file aside and puts back the one the
   backup set holds. It also restores `PROJECT` into the new project `NEWNAME`.
   It prints the time of the backup, and the accounts and agents that change.
3. Start the web service. With `revoke`, every carrier credential is revoked
   too: sign in, issue the carrier a new one and put it into its config, or the
   next step gets 401.
4. Read the feed: `wake_error` is gone.

This puts back the **whole** web state, not only the enrollments: accounts,
memberships and credentials return to the time of the backup, and every session
is signed out. With `keep`, a credential revoked since then works again, and one
issued since then is gone. What else changed since the backup is lost:

- passwords, and accounts and agents that were created or disabled;
- projects registered with the web service, and its settings;
- coordinator notes, handover notes, nudges and wait snoozes;
- wake enrollments, and the record of wakes: one delivered since the backup may
  be delivered again if its move is still current;
- the audit events, and the receipts by which a repeated request is known.

Pending invites, unused password-reset links and unfinished interview links are
revoked. Two things are left to clean up: the project `NEWNAME`
(`retire-project`; its name cannot be used again), and the copies
`<state file>.before-restore-<UTC time>`, which hold password and credential
hashes. Delete those once the restore is verified, and not before you have
looked in them for what you need.

Read [Operations](../../docs/OPERATIONS.md) first. The kit has no command that
restores the enrollments alone.

The configured inbox directory path must not pass through a symlinked ancestor.
The writer checks the final directory component and its files without following symlinks.
