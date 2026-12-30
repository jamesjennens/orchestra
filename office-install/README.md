# Office Orchestra on two machines

- **WILL DO:** bring office Orchestra back on the office Linux desktop from the copy taken on 12-21, and keep a stopped spare copy on a second machine, refreshed every hour.
- **WON'T DO:** touch capture, reference data, the desk PCs or any other service. It changes no firewall or IT setting without his separate yes.
- **HE'LL SEE:** the Orchestra web page with his projects as they were in the copy. One agent's VS Code Bridge connects. A one-line status on the spare machine shows "spare: last copy hh:mm, stopped".

This folder holds `orc.sh`, the office helper script. It sits beside the office release file (`orchestra-office-*.tar.gz`, its `.sha256`, and `office_release.py`) on each machine. The two machines are called **the primary** (which runs the service) and **the spare** (which holds copies, with its service stopped).

## Settings

The first run of `sh orc.sh` writes `orc.conf` beside it, with defaults, and stops. Read it and change what is wrong.

- `BASE`, the folder that `setup` installs into, must be writable by its own account only: a start under systemd refuses a folder that others can write, and names the `chmod go-w` that puts it right.
- `GITDIR` is empty by default. Leave it empty when `git` is already on PATH. Otherwise set it to the folder that holds git on that machine. No default folder is shipped.
- `PEER` is the ssh name of the other machine: the spare, on the primary; the primary, on the spare. `PEER_ORC` is the path of `orc.sh` on that machine. Both are empty by default; `ship` and `take-over` refuse until both are set. An older orc.conf may call them `SPARE` and `SPARE_ORC`. `PEER` holds only letters, digits, dots, dashes, `@` and colons, and never begins with a dash.
- `SINGLE_MACHINE` is `no`. Set it to `yes` only on an installation with one machine and no spare. With `PEER` empty, the primary starts only when it says `yes`.
- `DRILL_PORT` and `DRILL_DBPORT` are the drill's own ports. An older orc.conf without them gets 7453 and 13317.
- `INDEPENDENT_APPROVAL` is `off`. With `on`, nobody approves what they delivered under their own name. With one person and their agents, this is the rule to use: the person approves the agents' work, and not their own. `OWN_PARTY_RULE=on` would refuse that too, so with one person it stops everything. Both may be on at once. `on` switches the rule on in the data folder at `setup`, at every `start` and at `take-over`, before the service answers anything. `off`, or no such line in an older orc.conf, changes nothing: it never switches off a rule that an operator switched on. Only an operator switches it off, with `admin.py coordinator-rules off --rule independent_approval`. A start by systemd at boot, without `orc.sh start`, leaves the rule as it was. The switch is recorded in the rules' audit, with the command and the unix user. Any other word is refused.
- `sh orc.sh status` says which of the two rules is on. It reads that from the settings file and the data folder, not from orc.conf. The service reads `OWN_PARTY_RULE` from the settings file once, at its start. So when that file was changed after the service was started (by `setup`, for example), status says what the file says, and that the running service keeps the rule it was started with until it is started again. When it cannot tell which came first (the start of the service is not known, or both lie in the same second), it says that too. A settings file that is missing, damaged or cannot be read is named as that. `INDEPENDENT_APPROVAL` is read from the data folder when a request uses the rule, so what status says of it holds at once.

orc.conf is written mode 0600. Its values are quoted, so a value with a space or a `$` stays as typed.

## Doing a step again

- **`sh orc.sh setup` can be run again.** A setup that stopped halfway (a program that cannot start, a full disk, Ctrl-C) is finished by the next setup. The data folder keeps a mark, `runtime/prepare.unfinished`, from the first file prepare writes until its last step. While the mark is there, the service does not start, `health` and `take-over` refuse, and each says to run setup (prepare) again. The next prepare does again what is missing: the programs, the folders, the settings, the check that bd starts and the Dolt settings. It keeps the database password it made the first time. It takes another `DBPORT` too, as long as nothing has been put into the data folder yet. A data folder that is finished stays exactly as it is; setup only checks its two programs again. With another `DBPORT`, it is refused.
- **One prepare at a time.** `prepare` holds a lock on the data folder itself, from its first look to its last write. A second one does not wait: it says that another one is running, and changes nothing. `setup` also takes `orc.lock`, as the other commands do. It may run while the service runs.
- **A program written without its receipt** (a stop at the wrong moment), or with a damaged one, gets its receipt at the next prepare, when it is exactly the program of the release at hand; its rights are then 755. Any other program is still refused. So is a link, or anything else that is no regular file, in the place of `runtime/bin/bd`, `runtime/bin/dolt` or a receipt, and a link in the place of `runtime` or `runtime/bin`: it is never followed.
- **A bd that cannot start on this machine** is replaced by the release's other build of the same version (the static one), when that one starts here. The new one is tried before the old one goes. A bd that starts is never replaced. One that does not answer within 60 seconds (a busy machine), or that could not be tried (a full disk), is not replaced either: prepare and setup end with exit code 1 and say that bd did not answer, and to run it again when the machine is less busy. The line also says that nothing was replaced, where that is certain. Every trial of bd has that limit, also the first one in setup: on a first setup `office_release.py install` makes it, on a repeated one `office_release.py verify`. Nothing is replaced while the service runs, and the service cannot start during a replacement: whether bd is replaced is decided by a look and a trial made while the service's lock is held. A bd that is changed or removed after that look is left as it is: prepare says so in one line, and is run again.
- **`sh orc.sh back` checks the older release first.** Before it switches anything, `office_release.py rollback` checks that the release's manifest can be read and names that release, that its Python starts here, that its bd and dolt archives are the pinned ones and both programs start here, and that its Python can load the service from its own files (`PYTHONPATH` does not count). It does not compare the installed files one by one with the release that was built. If one of these fails, nothing is switched, and the line says what is wrong and that `activate --release ID` picks another release. A program that only did not answer is no such fault, and neither is a machine without room for the check (disk, memory, open files): the line says that nothing was changed, and `back` can be run again when the machine is less busy. When it happens after the switch, in the last check, the older release is the current one already and a second `back` would go forward again: the last line says so, and what to run instead. Interface warnings stay warnings.
- **What these checks do not hold off.** They catch damage without intent: a person who can write in the folders of the service's own account can change its programs, its receipts and an installed release, and neither the way back nor prepare holds that off.
- **One release change at a time.** `install`, `activate` and `rollback` take `install/.office-release.lock`. A second one does not wait: it says that another one is running, and changes nothing.
- **Plain errors.** A release file that is cut short or missing, an install folder that does not exist, a relative `--root`, a folder this account cannot write, or a folder, a pipe or anything else that is no file in the place of `office.json`: each is one sentence and exit code 1, not a Python traceback.

## Shipping copies to the spare

`sh orc.sh ship`, on the primary, while the service runs:

1. `admin.py backup --all` backs up every project and the web-state pair.
2. `admin.py backup-status --require-complete` checks the set. If any project is not complete, nothing is shipped, and the project is named.
3. `admin.py backup-copy` copies the complete set into a staging folder. Any skipped project stops the ship, and is named.
4. `orc.sh` checks both records (`backup-status.json` and `backup-copy-run.json`) with the kit's own validators. Both must say complete for the same projects, and the copy must hold the current web-state pair. Right after its own backup, ship takes the sha256 of the web-state pair and of `backup-status.json`; it takes them again after the copy, and in the copy. If they differ, another backup ran in between, and nothing is shipped. The sha256 values go into the copy as `orc-ship.json`. It writes `SHA256SUMS` over every file in the copy and `SHA256SUMS.dirs` listing every folder, in a private staging folder, and sends the folder over ssh to the spare (`sh orc.sh receive STAMP` there). A failed `tar` on the primary's side fails the ship.
5. The spare checks every member of the stream before it unpacks anything: only plain files and folders inside `STAMP/`, no link of any kind, no absolute path, no `..`. It then checks the file list: every line names a plain path inside the copy, the files listed are exactly the files there, and the folders are exactly the folders of those files plus the ones `SHA256SUMS.dirs` lists. A file named `SHA256SUMS` deeper in the copy is an ordinary listed file. Then come the records (including `orc-ship.json`), and only then the checksums. Just before it publishes the copy, it reads its own role again. It keeps the copy under `copies/STAMP`, mode 0700 and 0600, and never replaces or nests one already there. It deletes the copies beyond the newest 48, each by its exact name. A copy it could not delete, or a partial copy it could not remove, is named on the line ship shows.

**Copies shipped before this release have no `orc-ship.json`,** and are refused. Upgrade both machines, then ship once.

**One command at a time.** The first command makes `BASE` itself without the lock, since the lock lies in it; everything else happens under the lock. Every `orc.sh` command that reads and then changes this machine's state takes `orchestra-office/orc.lock` (`flock`) first, and holds it to its end. A second one waits. This covers `setup`, `start` (until systemd has the service), `project`, `finish`, `unstick`, `fence`, `ship`, `receive`, `take-over`, `recover`, `role`, `timer`, `drill` and `backup`. The lock covers only the backups `orc.sh` runs. A kit backup started some other way can still write the web-state pair during a ship; ship then sees the sha256 change and stops. While a ship runs, nobody starts `admin.py backup` by hand: the copy could then hold the halves of two backups.

Every copy holds the web-state pair, which holds password and credential hashes. Copies are kept mode 0700 and 0600, under the spare user's own folder.

## Timers (never root)

`sh orc.sh timer on` writes a systemd **user** timer for the account that runs Orchestra. It refuses as root.
- **On the primary,** it runs `sh orc.sh ship` every hour from 07:00 to 19:00, plus once at 19:30, Toronto time. It also records that schedule with the kit (`admin.py backup-schedule --note`).
- **On the spare** (or a fenced machine), it runs the weekly drill on Sundays at 03:00, Toronto time.

The timers follow the role. Once `timer on` has been typed on a machine, a take-over, a fence or a fail-back switches them: the ship timer runs only on the primary, the drill timer only on a spare or fenced machine.

`sh orc.sh timer off` stops both timers and keeps the unit files, renamed `.off`.

## The weekly restore drill (spare)

`sh orc.sh drill` does the following:
1. It restores the newest copy that checks out into `drill-scratch/<time>`. The web state is restored with every credential revoked.
2. It starts a scratch service on its own ports (`DRILL_PORT`, `DRILL_DBPORT`), local only, and runs the kit's `office_verify` against it.
3. It stops the scratch service, and deletes the scratch folder by its exact path. The copy is first copied into a private folder in the scratch, and checked there in full. It refuses if the path is not exactly that folder, or is a link.

If the scratch folder cannot be deleted, the drill is FAILED, whatever the check said, and the line names where the folder was kept. An interrupted drill (Ctrl-C, a stop) also stops the scratch service and deletes the scratch folder, and is recorded as FAILED.

The result line, for example `drill 2026-12-27 08:00Z: copy 20261226T233000Z, 4 projects restored, check PASSED`, is the second line of `sh orc.sh status` on the spare.

## The role of each machine

Each machine carries a role marker, `orchestra-office/role`: `primary`, `spare` or `fenced`, with an epoch that grows by one at every take-over. Set it once on each machine, **after `setup` and before the first start**: `sh orc.sh role primary` on the primary, and `sh orc.sh role spare` on the spare. Without a role, nothing starts. After that, only take-over changes it. `sh orc.sh role` shows it. The marker is a plain file: a link, or a marker that cannot be read, is refused, never read as "no role".

- **Before every start,** whether by `sh orc.sh start` or by systemd after a reboot, the gate (`sh orc.sh gate`) runs. `sh orc.sh service on` writes it into the unit.
- **A unit written before the gate** (or one that differs from it) is rewritten, reloaded and checked as loaded by systemd before this machine sets its role, starts, ships, receives, drills or takes over. If systemd does not confirm it, the command refuses.
- **The gate refuses:**
  - on a spare (it starts only through take-over);
  - on a fenced machine (the other one took over);
  - when the other machine says it is the primary;
  - when the other machine's service is running, or it cannot say it is stopped;
  - when the other machine does not answer, or answers with something that is not a role line;
  - with `PEER` empty, unless `SINGLE_MACHINE=yes`.
- **If the spare does not answer,** the primary does not start, and `sh orc.sh status` shows: `primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"`. Type that, with the real reason. It is logged in `logs/role.log`. It counts for that one start only. `start` makes the gate's checks itself, under the lock, and leaves the gate a one-use record. The gate takes that record only while that same start holds the lock. A later start or a reboot asks again.
- **"Stopped" means confirmed stopped.** When systemd does not answer, the service state is "unknown", and nothing treats that as stopped.
- **Ship checks the other machine first.** If the other machine is the primary at a newer epoch, ship stops this machine's service (confirmed) and marks it fenced. At the same epoch it refuses and fences nothing. If the other machine is a primary from an older epoch, ship fences it, and ships only when that fence is confirmed.
- **On the spare,** `sh orc.sh status` shows `spare: last copy hh:mm, stopped`.

## Take-over (James only)

On the spare, when the primary is down: `sh orc.sh take-over`. Handover between two machines is not released yet: take-over refuses, and changes nothing, unless `orc.conf` on that machine says `HANDOVER=on` (the default is `off`).

1. **It asks the primary over ssh.**
   - If the primary answers, its service must be stopped. Otherwise take-over refuses.
   - If the primary does not answer, that alone is not enough. Type `sh orc.sh take-over --primary-is-off "REASON"`. The reason is logged.
2. **It picks the newest copy that still checks out** (its file list, its records and its checksums). A damaged one is passed over and named.
3. **It sets the spare's own runtime aside** as `runtime.spare-<time>` (never deleted; a name already in use gets `-2`, `-3` and so on, and is never replaced).
4. **It restores every project** into a fresh runtime **at the runtime's own place** (`runtime`), so every path the kit records (the database folder, each project's backup folder) names the place it runs from. It copies the chosen copy into a private folder and checks it there in full, just before use: the file list, the folder list, the records, the checksums. It then uses `restore-new NAME NAME --same-name`, and brings the web state back with the last project.
5. **Only if every restore worked,** it fences the old primary (its marker `fenced`, its service confirmed stopped). If that machine answers but cannot be fenced, nothing is switched. It then marks this machine primary, installs and enables the service unit if there is none, starts the service, and checks that the runtime that runs is the one it restored.
6. **If anything fails,** the machine goes back to what it was (spare or fenced) with its service stopped (confirmed), and its own runtime back in place. The partial runtime is kept as `runtime.next.failed-<time>`. Once the fence of the other machine has been tried, the epoch stays at the new one: it never goes down.
7. **If the take-over is cut off** (Ctrl-C puts things back at once; a power loss or kill cannot), the record `take-over.journal` stays. Until it is dealt with, nothing starts on this machine. Run `sh orc.sh recover`. It reads the record as data, never runs it. It refuses a record it does not fully understand, and refuses to move any folder but the runtime the take-over set aside (checked by its identity). It stops the service (confirmed), sets the restored runtime aside, and puts the spare's own runtime back. It sets the marker back to its role at the highest epoch reached, sets the timers to match, and removes (and names) what the take-over left, such as `runtime.next.json`. If the take-over had reached its switch and the service runs, recover refuses: look at it by hand.

**Agent credentials:**
- The copy's agent credentials are kept (`--credentials keep`). Every session is signed out.
- Take-over prints what this run's web-state restore says came back enabled or live since the copy. Revoke those again by hand.
- It cannot show a credential revoked or changed on the old primary after the copy was taken. Take those from the old primary's own record (its web state and audit, once it can be read) and revoke them again here.
- If the old primary may have been compromised, use `sh orc.sh take-over --revoke-credentials`. Every agent credential is then revoked, and each agent needs a new one issued in the web interface.

**Operators and the approval rule:**
- The operators the copy records come back with it (`restore-new --restore-operators`). The re-grant and its reason (`take-over from copy STAMP`) are in the audit. Take-over names them in its last lines. Without them, nobody could switch a rule on the new primary. An operator who was removed on the former primary after the copy was taken comes back with it: take-over says so, with the command that removes one again.
- With `--revoke-credentials` the operators are left out too, and take-over says so. It prints the command that adds one (`admin.py operators add NAME --actor OPERATOR --reason 'TEXT'`).
- Take-over does not compare orc.conf with the other machine's. `INDEPENDENT_APPROVAL=on` here switches the rule on in the new runtime before its first start. The copy does not record whether the old primary had the rule on, so with `off` here the new primary starts with it off, and take-over says so in its last lines.

Then point each agent's Bridge at this machine.

**A second take-over is refused** while this machine is the primary.

**Failing back,** at a quiet time. It is a take-over too, so `orc.conf` on the old primary must say `HANDOVER=on`:
1. Run `sh orc.sh ship` on the acting primary. The fenced old primary takes the copy.
2. Run `sh orc.sh stop` on the acting primary.
3. Run `sh orc.sh take-over` on the old primary. It fences the acting primary at a new epoch.
4. Check the result with `sh orc.sh status` on both machines:
   - **the old primary** is primary at the new epoch. Its service unit (`systemctl --user status orchestra-office.service`) is enabled and running, with the gate. If `timer on` was typed there, its ship timer is on and its drill timer off.
   - **the acting primary** is fenced, its service stopped. Its service unit stays enabled, and the gate keeps it stopped. If `timer on` was typed there, its ship timer is off and its drill timer on. A fenced machine takes copies and runs the drill like a spare.

Nothing is merged: the newest complete copy wins, and each set-aside runtime is kept.

## What the copies hold

Every copy holds the web-state pair: account password hashes and agent credential hashes. On the spare, copies are protected by file permissions only (folders 0700, files 0600, under the spare user's folder). **Anyone with root on the spare can read them.** They are not encrypted at rest; that is a later decision for James.
