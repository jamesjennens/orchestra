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
- **Registering touches nothing.** `add` makes no privileged call and opens no file of the lane.

### Each pass

1. The pass re-reads the watches.
2. For each lane user with at least one watch, it makes **one** call:

       sudo -n -u USER -- /usr/bin/stat --printf='%f %Y %n\n' -- ROOT DIRS... MARKERS...

   - The call is an argument list, never a shell.
   - It runs with `PATH=/usr/bin:/bin`, `LC_ALL=C` and a 15-second timeout.
   - For the program's own user, `stat` runs without sudo.
3. Each watch is then judged:
   - **Fired:** a registered name is a regular file, and every folder from the root down is a real directory. A
     marker that was there before the watch was added fires on the first pass. The pass prints one `FIRED done`
     or `FIRED blocked` line per marker present, and drops the watch.
   - **Refused:** a registered name exists but is not a regular file (a symbolic link, a directory, a FIFO), or a
     folder on the way is not a directory. The pass prints one `REFUSED refused-not-regular` or
     `REFUSED refused-not-directory` line and drops the watch. It never reports it as fired.
   - **Stale:** this program's own clock says the watch is at least its TTL old. The TTL defaults to 24 h and may
     be set from 1 h to 168 h. The pass prints one `STALE` line and drops the watch.
     - A marker's mtime is never used: a lane user can set it.
     - If the clock goes backwards, no watch is pruned.
     - If a watch fires and turns stale in the same pass, it is reported fired.
4. **A failed call is not evidence.** For that user, nothing fires and nothing is refused in that pass, and the
   pass line counts `errors`. Only the TTL can prune those watches. A call failed if:
   - sudo was refused;
   - the call timed out;
   - it exited with a code other than 0 or 1;
   - the root's own line is missing.

   sudo refusing exits 1, as a missing path does, which is why the root is always asked for.
5. The pass writes its lines, saves the pruned watches, then writes **one** pass line:

       2026-12-23T02:40:00Z donewatch pass watches=12 users=3 calls=3 sudo=2 fired=1 stale=0 refused=0 errors=0 elapsed=0.21s

### Where the lines go

- **Destinations:** stdout, and `donewatch.log` beside the config (mode 600, never through a symbolic link).
- **Size:** the log is rotated once, at 256 KiB, to `donewatch.log.1`, so the two files hold at most 512 KiB. A line
  is at most about 600 bytes.
- **Never syslog or journald:** the program writes nothing there, and `stat`'s error output is counted, never
  copied.
- **sudo's own logging:** sudo still logs each privileged call itself, about three journal lines per call. That is
  at most one call per lane user per pass, against v4's two per watched line.

## Caps: each one refuses, nothing is dropped

| Cap | Default | Ceiling |
| --- | --- | --- |
| watches | 100 | 250 |
| marker names per watch | 4 (DONE plus 3 siblings) | 4 |
| markers (all names of all watches) | 400 | 1,000 |
| lane users in the config | 8 | 16 |
| calls per pass | the lane users with watches | 16 |
| bytes of one call's arguments | 32,768 | 32,768 |
| seconds between passes | 300 | a floor of 60 |

- The config's `limits` may lower a cap. A value above its ceiling refuses to start.
- `add` past a cap exits 3 with one sentence naming the cap, and the state is not changed.
- A state or config over a cap (a hand edit) makes `run` refuse to start (exit 2). Nothing is truncated.
- Before each call, a pass checks that it has made fewer calls than there are lane users with watches. If not,
  it stops with `donewatch pass ABORTED calls-guard` and prunes nothing.

## The config

See `donewatch.json.example`.

- **Fields:** `sudo` and `stat` (absolute paths), `users` (each lane user with its roots), and optional `limits`.
  It holds no secret, and an unknown field refuses to start.
- **The file itself:** the program refuses a config that is a symbolic link, is not a regular file, belongs to
  another user, or is readable by its group or others (`chmod 600`).
- **Files beside it:** the state (`donewatch.state.json`), the log and two lock files live next to the config.
  - Every change is atomic and is made under a lock.
  - A second `run` is refused while one is running.

## Privilege: what the operator gives it

The program needs `sudo -n -u USER` for each lane user it watches. Today it runs on **whatever** `sudo -n -u
USER` rights the operator already has.

The recommended narrowing is a sudoers rule allowing **only `stat`**:

    PMUSER ALL=(lane1,lane2,...) NOPASSWD: /usr/bin/stat

- **Why `stat` is safe:** it cannot run a command, write a file or open one. Without `-L` (and this program never
  passes `-L`), it does not follow a link in the last component.
- **Do not use `find`:** a rule for `find` would let the PM run any command as the lane user, through `-exec`.
- **Who makes the change:** a sudoers rule is a system change for the host's owner. This kit does not make it.

If a lane folder is readable by the PM's own user (an ACL), no sudo is needed for that user: name the PM's own
user in `users`, and `stat` runs directly.

## Why polling and not inotify

- **Permissions:** the markers are in other users' folders. inotify would need a root process, or one process per
  lane user.
- **It misses events:** inotify sees nothing while it is down (a reboot or a restart), so it needs a rescan anyway.
- **No stdlib support:** Python's standard library has no inotify.

One bounded `stat` per lane user per pass is simpler and costs little.

## Limits of this reference

- **Tests:** it is tested with a fake counting sudo on temporary trees and the real `stat`
  (`tests/test_donewatch.py`).
- **One run per config:** it is one instance per config, held by a lock file.
- **No panes:** it reads no tmux pane and types nothing. Pane checks belong with the exact-target fix of
  kittrial-5bb.755.
- **POSIX only:** it refuses to start on a system that is not POSIX, though it still imports everywhere.
