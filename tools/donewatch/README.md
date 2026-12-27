# Reference DONE watch (kittrial-5bb.754)

A program to **copy and run as the PM's own user**, as `tools/wake/` and `tools/nudge/` are: not a service the
kit runs. It tells a PM when a lane has written its DONE marker (or a BLOCKED or QUESTION file), and does so
with a bounded, fixed cost. It replaces hand-made shell watchers. One of those made about 6,200 sudo calls per
pass and flooded journald until the host stopped answering (STALL_LOG 2026-12-23).

    python3 donewatch.py --config ~/.orchestra/donewatch.json add --user opusk3 \
        --dir /home/opusk3/work/k754plan/out --done DONE-k754plan --blocked BLOCKED-k754plan.md
    python3 donewatch.py --config ~/.orchestra/donewatch.json list
    python3 donewatch.py --config ~/.orchestra/donewatch.json remove w-0123456789ab
    python3 donewatch.py --config ~/.orchestra/donewatch.json run            # a pass every 300 s
    python3 donewatch.py --config ~/.orchestra/donewatch.json run --once     # one pass

## What it does

### A watch

A watch is one folder, one `DONE-<tag>` name and up to three sibling names (`BLOCKED-`, `QUESTION-` or
`QUESTIONS-<tag>`), for one lane user.

- **The folder:** it must be 1 to 3 plain folders below a root that the config gives that user. Plain means
  letters, digits, `.`, `_` and `-`, starting with a letter or digit, so `..` is never allowed.
- **The names:** the names are exact, never globs. Register every name the task tells the lane to write, for
  example both `BLOCKED-x.md` and `BLOCKED-x`.
- **Known gap:** a marker written under a name you did not register never fires. The watch's TTL is the
  backstop: when it runs out, the watch is reported `STALE`, and you go and look.
- **Registering touches nothing.** `add` makes no privileged call and opens no file of the lane. For a watch under
  the program's own user it opens the root folder, to check that it is a real folder of that user (see "Whose eyes it
  looks with").

### Each pass

1. The pass re-reads the watches.
2. For each lane user with at least one watch, it makes **one** call:

       sudo -n -u USER -- /usr/bin/stat --printf='%f %Y %n\n' -- ROOT DIRS... MARKERS...

   - The call is an argument list, never a shell.
   - The two programs are fixed: `/usr/bin/sudo` and `/usr/bin/stat`. The config cannot name another.
   - It runs with `PATH=/usr/bin:/bin`, `LC_ALL=C` and a 15-second timeout.
   - For the program's own user there is no call and no `stat`: one forked child of this program looks at all that
     user's watches, only below a root which that user owns (see "Whose eyes it looks with"), with the same 15-second
     limit.
3. Each watch is then judged:
   - **Fired:** a registered name is a regular file, and every folder from the root down is a real directory. A
     marker that was there before the watch was added fires on the first pass. The pass prints one `FIRED done`
     or `FIRED blocked` line per marker present, and drops the watch.
   - **Refused:** a registered name exists but is not a regular file (a symbolic link, a directory, a FIFO), or the
     root or a folder on the way is not a directory (a symbolic link is not one). The pass prints one
     `REFUSED refused-not-regular` or `REFUSED refused-not-directory` line and drops the watch. It never reports it
     as fired. A root that is not a directory refuses only the watches under that root. A stored watch under the
     program's own user is `REFUSED refused-root-not-own`, with no look below the root, unless the pass can confirm
     that this user owns the root: it belongs to another account, is gone, or cannot be opened.
   - **No evidence:** there is no record for a folder on the way (the lane has not made it yet, or it was moved).
     The watch neither fires nor is refused, whatever else was printed; only its TTL can drop it.
   - **Stale:** this program's own clock says the watch is at least its TTL old. The TTL defaults to 24 h and may
     be set from 1 h to 168 h. The pass prints one `STALE` line and drops the watch.
     - The TTL uses the registration age only, never a marker's mtime, which a lane user can set. The mtime is part
       of the evidence: it must be in range (see 4), and the `FIRED` line reports it.
     - The age is the clock now minus the clock at registration. If the clock goes backwards, a watch expires later
       only by as much as that makes it look younger: one that is still past its TTL is still `STALE`. A marker that
       is there still fires.
     - If the clock goes back so far that a watch seems registered more than a day ahead, the state is refused and
       every watch is kept until the clock is right again. A `run` that is already going aborts its pass; a `run` or
       `run --once` started then refuses to start (exit 2).
     - If a watch fires and turns stale in the same pass, it is reported fired.
4. **A failed call is not evidence.** For that user, nothing fires and nothing is refused in that pass, and the
   pass line counts `errors`. Only the TTL can prune those watches. A call failed if:
   - sudo was refused;
   - the call timed out;
   - it exited with a code other than 0 or 1;
   - it printed more than 256 KiB. The output is counted while it is read: once it exceeds the limit, the call is
     stopped and all of it is discarded (exactly 256 KiB is still accepted);
   - the last line is cut short, a line is not a record, a path is reported twice, or a path nobody asked for is
     reported;
   - a field is out of range: an mtime that is negative or beyond signed 64-bit seconds, a mode above 16 bits, or a
     mode without a file type that exists. A real link, FIFO, socket or device is in range, and is refused as the wrong type. A lane that
     dates a marker before 1970 therefore voids its own user's calls until the marker is gone or the TTL runs out;
   - it exited 0 without a record for every path;
   - a root's own record is missing.

   sudo refusing exits 1, as a missing path does, which is why the roots are always asked for. A missing marker is
   ordinary and is not an error.

   **Isolation needs separate files.** A call that fails voids only its own user's batch, but a file that several
   users' batches can see (a shared root, or overlapping watches) can void each of those batches, for example with an
   mtime before 1970. If one lane must not be able to hold up another's watches, give each lane user roots that no
   other configured user shares.

   **The program's own user:** the child's answer is checked as a call's is. If the child runs out of time, crashes,
   answers anything that is not whole and valid, or ends in a way this program cannot confirm as a success, or if the
   pipe to it fails, none of that user's watches has evidence in that pass: none fires, is
   refused or is dropped, except by its TTL. If only one watch's look fails, or finds an mtime out of range, only that
   watch has no evidence. Either way the pass line counts one error for that user. The child is killed at the limit. If
   it does not end even then (a hung mount can block it in the kernel), the pass goes on, and the same running process
   makes no second child until the first has gone. An error while the child is ended or the pipe is closed counts in the
   same way: one error, and the pass goes on.

   **What the child holds:** it first lists its open files and closes every one but its pipe. Only then does it look at
   anything, so a look that hangs holds no lock and blocks no other `run`. If the list is missing or a close fails, the
   child ends at once and does not look, and the pass counts an error.

   **Ctrl-C, SIGTERM and SIGHUP** are held back from just before the child is made until it has been ended and its pipe
   closed. This program asks ten times a second whether one is waiting. If so, it ends the look, and the signal acts as
   soon as the child has been dealt with (up to one second more if the child does not end). A second Ctrl-C changes
   nothing about that. A signal that this program was started to ignore (`nohup`) does not end a look. Where the
   signals cannot be held back, no child is made and the pass counts an error. The child itself never acts on them:
   this program ends it with SIGKILL. If this program is killed first, the child ends by itself after its look.

   **During a call for a lane user** they are held back in the same way, until the call has been ended and its pipe
   closed. `sudo` and `stat` are not born with them held back. Each step of that ending is done even if another one
   fails, and any failure is one error: the answer does not count. If the signals cannot be let through again at the
   end, that is an error too, and it is tried once more. If that fails as well, here or after a look, the program ends
   at once (exit 1): it could no longer be stopped, and the next `sudo` would be born with the signals held back.
   Where the signals cannot be held back, the call is made all the same, and an interrupt at the wrong moment can leave
   its `sudo` running. The exception is a program that was started with SIGCHLD ignored: then the call is not made, the
   pass counts an error, and a line says so.

   **One thread:** holding a signal back works only in a process with one thread, as this program is. If something gives
   it a second one (a debugger, or a program that imports this file and calls `main()`), that counts as "cannot be held
   back": no look for its own user, one error, and a line that says so. A program that imports the file and uses
   `Watcher` itself is not checked for that look unless it sets `watcher.child.alone = True`.

   sudo runs as root, so this program may not be allowed to stop a call that hangs. It then stops waiting, and the
   **same running process** launches no new call for that user (each pass counts an error) until the old one has
   ended.
   - **The limit of that:** only the running process remembers the hung call. Each `run --once`, and a `run` that was
     restarted, starts without that memory and may launch one more call beside it. If you start `run --once` from a
     timer and passes keep counting errors, look for `sudo` processes left over before you go on, or use `run`.
5. The pass writes its lines, saves the pruned watches, then writes **one** pass line:

       2026-12-23T02:40:00Z donewatch pass watches=12 users=3 calls=2 launched=2 sudo=2 fired=1 stale=0 refused=0 errors=0 elapsed=0.21s

   `calls` counts the calls the pass **attempted**, and `launched` those that really started a process. They differ
   when a user's last call still hangs, or when no process could be started (no such program, no free process or
   descriptor, or an error in this program before the start). After any other error at the start itself nobody can
   tell, and the call counts as launched. `sudo` counts the launched calls that went through sudo, which now is all of
   them. The program's own user counts in `users` but not in `calls`: that look is made by a child of this program, not
   by a call.

   `errors` counts the users whose call or look failed in this pass. If the reason is something that broke in this
   program itself, one line before the pass line says what: `donewatch LOOK-FAILED user=USER` and a short sentence of
   this program, or the type of the error, its number if it has one, and the place in this file, such as `OSError
   EMFILE at launch:470`. A call that is not made because the user's last one still hangs has no such line. The
   error's own text is never shown, because it may be long and hold anything.

   `errors` does not count log or state trouble; those have lines of their own:
   - **`donewatch pass ABORTED state: ...`:** the state file is damaged. It is left as it is and nothing is pruned.
     If this happens at the end of a pass, the pass line still follows, and the watches just reported are reported
     again by the next good pass.
   - **`donewatch pass ABORTED calls-guard ...`:** see the caps below.

   The exit codes are 0, 1, 2, 3 and 4:
   - **1:** an error that nobody expected ended the program. It prints one line, `donewatch: stopped by an unexpected
     error:` with the type and the place as above, and no Python traceback. An error that ends a `run` after its start
     is always this one, also when a file is missing. `MaskLost` means that Ctrl-C, SIGTERM and SIGHUP could not be let
     through again.
   - **2, refused to start:** the config, the state, the folder, an option or the run lock was refused before the
     first pass. A state that is already damaged when `run --once` starts gives 2, not 4.
   - **3:** `add` or `remove` was refused.
   - **4:** `run --once` started, and its pass was then aborted. `run` without `--once` goes on to its next pass.

### Where the lines go

- **Destinations:** stdout, and `donewatch.log` beside the config (mode 600, never through a symbolic link).
- **Size:** the log is rotated once, at 256 KiB, to `donewatch.log.1`, so the two files this program writes hold at
  most 512 KiB. A line is at most about 600 bytes. A file that was already there and is refused (see below) is left
  as it is, so it can make the total larger until you move it away.
- **When the log cannot be written:** each line still goes to stdout, followed by a `LOG-UNWRITABLE` line with the
  reason, and the pass goes on. The program never writes to, rotates or replaces a `donewatch.log`, and never
  replaces a `donewatch.log.1`, that is not a regular file of its own with mode exactly 600, or that is over 256 KiB.
  Move the file away, or `chmod 600` it, to go on.
- **Never syslog or journald:** the program writes nothing there, and `stat`'s error output is discarded.
- **sudo's own logging:** sudo still logs each privileged call itself, about three journal lines per call. That is
  at most one call per lane user per pass, against two per watched line in v3 of the hand-made watcher.

## Caps: each one refuses, nothing is dropped

| Cap | Default | Ceiling |
| --- | --- | --- |
| watches | 100 | 250 |
| marker names per watch | 4 (DONE plus 3 siblings) | 4 |
| markers (all names of all watches) | 400 | 1,000 |
| lane users in the config | 8 | 16 |
| calls per pass | the lane users with watches | 16 |
| bytes of one call's arguments | 32,768 | 32,768 |
| seconds between passes | 300 | 86,400, with a floor of 60 |

- The config's `limits` may lower a cap. A value above its ceiling refuses to start.
- `add` past a cap exits 3 with one sentence naming the cap, and the state is not changed.
- An `--interval` below the floor is raised to it; one above 86,400 refuses to start.
- A state over a cap (a hand edit, or a cap you lowered) makes `run` and `add` refuse (exit 2). Nothing is truncated.
  `list` and `remove` still work, so you can prune it. A config over a cap refuses every command.
- Before each call, a pass checks that this is a lane user with watches and that it has made no call for this user
  yet, so there are never more calls than such users. The program's own user is not one of them. If not, it stops with `donewatch pass ABORTED calls-guard` and prunes nothing.

## The config

See `donewatch.json.example`.

- **Fields:** `users` (each lane user with its roots) and optional `limits`. It holds no secret, and an unknown
  field refuses to start. That includes `sudo` and `stat`: the programs are fixed, so remove those two fields.
- **The file itself:** the program refuses a config that is a symbolic link, is not a regular file, belongs to
  another user, or is readable by its group or others (`chmod 600`).
- **Its folder:** it must belong to the user who runs the program and must not be writable by its group or others
  (`chmod 700`), or the program refuses to start. Whoever can write there could swap the state or a lock.
  - The folder part of `--config` is resolved once, at the start, as the system resolves it. The config and every
    file beside it are then opened under that one folder. A folder part that the system could not follow, such as
    `missing/..`, is refused. So a symbolic link in the folder part is allowed, and what
    it leads to is what is checked and used; the config file itself must not be a link.
  - The folders above it are not checked. Keep the config where only you or root can rename them.
- **Files beside it:** the state (`donewatch.state.json`), the log (`donewatch.log`, `donewatch.log.1`) and two lock
  files (`donewatch.lock`, `donewatch.run.lock`) live next to the config.
  - Every change of the state is atomic and is made under a lock.
  - A second `run` is refused while one is running.
- **One instance per config folder:** two configs in one folder would share the state, the log and the locks. Give
  each its own folder.
- **A damaged state is refused, never repaired:** one that is not valid JSON, gives a member twice, has another
  `schema`, or holds a watch outside the rules above (for example a registration time before 2020 or more than a day
  ahead) refuses every command with one sentence, and the file is left exactly as it was.

## Privilege: what the operator gives it

The program needs `sudo -n -u USER` for each lane user it watches. Today it runs on **whatever** `sudo -n -u
USER` rights the operator already has.

The recommended narrowing is a sudoers rule allowing **only `stat`**:

    PMUSER ALL=(lane1,lane2,...) NOPASSWD: /usr/bin/stat

- **Why `stat` is safe:** it cannot run a command, write a file or open one. Without `-L` (and this program never
  passes `-L`), it does not follow a link in the last component.
- **Do not use `find`:** a rule for `find` would let the PM run any command as the lane user, through `-exec`.
- **Who makes the change:** a sudoers rule is a system change for the host's owner. This kit does not make it.

### Whose eyes it looks with

| The watch names | The lookup runs as | Allowed when |
| --- | --- | --- |
| a lane user | that lane user, through sudo | always, below a root configured for that user |
| the program's own user | the program's own user (the PM), in a child of this program: no sudo, no `stat` | the PM is shown to own the root, at `add` and at every pass |

For a folder of another account, always register that account, even if an ACL lets the PM read it. Looking as the PM
would let the lane point the look at anything the PM may see. `add` refuses a watch under the program's own user when
its root belongs to another account, is not there, or is not a real folder (a link to one is not). It also refuses if
the look at the root fails in any way, even when it closes the root again, or takes more than 15 seconds.

## What it trusts, and what it does not

- **What a marker proves:** only that a regular file with this exact name exists, with this mtime. Nothing else is
  taken from it, and it is never opened.
- **For a lane user's watch, `stat` runs as that lane user,** so it sees only what that user may see. The lane user is
  already trusted to write its own markers: a lane that plants a link gains nothing it could not get by writing DONE
  itself.
- **For the PM's own watch, the program looks as the PM,** who may see much more than a lane. So the look is confined:
  - It opens the root without following a link, and goes on only if that open folder is a directory the PM owns.
  - It opens each folder below from the one before it, never through a link, and looks at the markers from the last
    one. It opens no marker.
  - So a link in the root's place or below it is refused, and nothing behind it is looked at, even if someone who may
    write in your folder plants it during the look.
  - **A device boundary:** a folder below the root whose device number differs from the root's (most mounts, or a
    subvolume with a number of its own) is refused as not a directory of that tree. To watch inside a mount, give the
    mount itself as the root. This is not a full mount boundary. It has two exceptions:
    - a bind mount of a folder from the **same** device has the same number, so the look goes into it;
    - **markers** are not checked for their device, so a file mounted over a marker's name is judged like any other.
      (On some overlay file systems a normal file has another number than its folder.)
  - The PM needs read **and** search permission (`r` and `x`) on the root and on each folder below it, since the look
    opens them. A root the PM may only search is refused, and its watch is dropped. A folder below it that the PM may
    only search gives no evidence, so its watch waits until its TTL.
  - The look is made in a child of this program, with the 15-second limit of a call. The child is a fork: it runs no
    other program, and nothing in the config, the state or the command line can change that.
  - What remains: a folder that is moved out of the root after the look opened it is still the base for the rest of
    that one look. The look is bounded in time and reaches only what is below that open folder.
- **You choose the roots.** Pick roots inside the home of the user the watch names, where only that user or root can
  rename the folders above. The program checks that a root is a directory and not a symbolic link, but it does not
  judge whether the root is a good choice, and it does not check the folders above it.
- **From the root down,** every folder must be reported as a real directory in the same call (or the same look), or the
  watch does not fire.
- **The race that remains, for a lane user's watch:** `stat` looks at the paths one after another. A lane user who
  swaps a folder for a link between two of those looks can make a marker outside the root count. What that can reveal
  is whether a file with a registered marker name exists there, and its mtime, and only where that lane user may look.

## Why polling and not inotify

- **Permissions:** the markers are in other users' folders. inotify would need a root process, or one process per
  lane user.
- **It misses events:** inotify sees nothing while it is down (a reboot or a restart), so it needs a rescan anyway.
- **No stdlib support:** Python's standard library has no inotify.

One bounded `stat` per lane user per pass is simpler and costs little.

## Limits of this reference

- **Tests:** it is tested with a fake counting sudo on temporary trees and the real `stat`
  (`tests/test_donewatch.py`, `tests/test_donewatch_hardening.py`,
  `tests/test_donewatch_hardening_r2.py`).
- **One run per config folder:** it is one instance per config folder, held by a lock file.
- **No panes:** it reads no tmux pane and types nothing. Pane checks belong with the exact-target fix of
  kittrial-5bb.755.
- **GNU `stat` only:** it needs `/usr/bin/stat` from GNU coreutils (for `--printf`) and `/usr/bin/sudo`. With
  another `stat`, every call fails and is counted in `errors`; nothing fires.
- **Linux's `/proc`:** the child that looks for the program's own user lists its open files in `/proc/self/fd`. Where
  that is missing, it does not look: `add` refuses, and each pass counts an error.
- **POSIX only:** it refuses to start on a system that is not POSIX, though it still imports everywhere.
