# Office Orchestra on two machines

- **WILL DO:** bring office Orchestra back on the office Linux desktop from the copy taken on 12-21, and keep a stopped spare copy on a second machine, refreshed every hour.
- **WON'T DO:** touch capture, reference data, the desk PCs or any other service. It changes no firewall or IT setting without his separate yes.
- **HE'LL SEE:** the Orchestra web page with his projects as they were in the copy. One agent's VS Code Bridge connects. A one-line status on the spare machine shows "spare: last copy hh:mm, stopped".

This folder holds `orc.sh`, the office helper script. It sits beside the office release file (`orchestra-office-*.tar.gz`, its `.sha256`, and `office_release.py`) on each machine. The two machines are called **the primary** (which runs the service) and **the spare** (which holds copies, with its service stopped).

## Settings

The first run of `sh orc.sh` writes `orc.conf` beside it, with defaults, and stops. Read it and change what is wrong.

- `GITDIR` is empty by default. Leave it empty when `git` is already on PATH. Otherwise set it to the folder that holds git on that machine. No default folder is shipped.
- `PEER` is the ssh name of the other machine: the spare, on the primary; the primary, on the spare. `PEER_ORC` is the path of `orc.sh` on that machine. Both are empty by default; `ship` and `take-over` refuse until both are set. An older orc.conf may call them `SPARE` and `SPARE_ORC`.

## Shipping copies to the spare

`sh orc.sh ship`, on the primary, while the service runs:

1. `admin.py backup --all` backs up every project and the web-state pair.
2. `admin.py backup-status --require-complete` checks the set. If any project is not complete, nothing is shipped, and the project is named.
3. `admin.py backup-copy` copies the complete set into a staging folder. Any skipped project stops the ship, and is named.
4. `orc.sh` writes `SHA256SUMS` over every file in the copy, and sends the folder over ssh to the spare (`sh orc.sh receive STAMP` there).
5. The spare checks the checksums and that the file list matches. It then keeps the copy under `copies/STAMP` and deletes the copies beyond the newest 48, each by its exact name.

Every copy holds the web-state pair, which holds password and credential hashes. Copies are kept mode 0700 and 0600, under the spare user's own folder.

## Timers (never root)

`sh orc.sh timer on` writes a systemd **user** timer for the account that runs Orchestra. It refuses as root.
- **On the primary,** it runs `sh orc.sh ship` every hour from 07:00 to 19:00, plus once at 19:30, Toronto time. It also records that schedule with the kit (`admin.py backup-schedule --note`).
- **On the spare,** it runs the weekly drill on Sundays at 03:00, Toronto time.

`sh orc.sh timer off` stops the timer and keeps the unit file, renamed `.off`.

## The weekly restore drill (spare)

`sh orc.sh drill` does the following:
1. It restores the newest copy that checks out into `drill-scratch/<time>`. The web state is restored with every credential revoked.
2. It starts a scratch service on its own ports (`DRILL_PORT`, `DRILL_DBPORT`), local only, and runs the kit's `office_verify` against it.
3. It stops the scratch service, and deletes the scratch folder by its exact path. It refuses if the path is not exactly that folder, or is a link.

The result line, for example `drill 2026-12-27 08:00Z: copy 20261226T233000Z, 4 projects restored, check PASSED`, is the second line of `sh orc.sh status` on the spare.

## The role of each machine

Each machine carries a role marker, `orchestra-office/role`: `primary`, `spare` or `fenced`, with an epoch that grows by one at every take-over. Set it once on each machine: `sh orc.sh role primary` on the primary, and `sh orc.sh role spare` on the spare. After that, only take-over changes it. `sh orc.sh role` shows it.

- **Before every start,** whether by `sh orc.sh start` or by systemd after a reboot, the gate (`sh orc.sh gate`) runs. `sh orc.sh service on` writes it into the unit.
- **The gate refuses:**
  - on a spare (it starts only through take-over);
  - on a fenced machine (the other one took over);
  - when the other machine says it is the primary;
  - when the other machine does not answer.
- **If the spare does not answer,** the primary does not start, and `sh orc.sh status` shows: `primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"`. Type that, with the real reason. It is logged in `logs/role.log`.
- **Ship checks the other machine first.** If the other machine is now the primary, ship stops this machine's service and marks it fenced.
- **On the spare,** `sh orc.sh status` shows `spare: last copy hh:mm, stopped`.

## Take-over (James only)

On the spare, when the primary is down: `sh orc.sh take-over`.

1. **It asks the primary over ssh.**
   - If the primary answers, its service must be stopped. Otherwise take-over refuses.
   - If the primary does not answer, that alone is not enough. Type `sh orc.sh take-over --primary-is-off "REASON"`. The reason is logged.
2. **It picks the newest copy that still checks out.** A damaged one is passed over and named.
3. **It marks the old primary `fenced`,** if that machine answers.
4. **It restores every project** into a fresh runtime (`runtime.next`). It uses `restore-new NAME NAME --same-name`, and brings the web state back with the last project.
5. **Only if every restore worked,** it sets the spare's own runtime aside as `runtime.spare-<time>` (never deleted), marks this machine primary, and starts the service.
6. **If anything fails,** the machine stays spare with its service stopped. The partial runtime is kept as `runtime.next.failed-<time>`.

**Agent credentials:**
- The copy's agent credentials are kept (`--credentials keep`). Every session is signed out.
- Take-over prints what the restore says came back enabled or live since the copy. Revoke those again by hand.
- If the old primary may have been compromised, use `sh orc.sh take-over --revoke-credentials`. Every agent credential is then revoked, and each agent needs a new one issued in the web interface.

Then point each agent's Bridge at this machine.

**A second take-over is refused** while this machine is the primary.

**Failing back,** at a quiet time:
1. Run `sh orc.sh ship` on the acting primary. The fenced old primary takes the copy.
2. Run `sh orc.sh stop` on the acting primary.
3. Run `sh orc.sh take-over` on the old primary.

Nothing is merged: the newest complete copy wins, and each set-aside runtime is kept.

## What the copies hold

Every copy holds the web-state pair: account password hashes and agent credential hashes. On the spare, copies are protected by file permissions only (folders 0700, files 0600, under the spare user's folder). **Anyone with root on the spare can read them.** They are not encrypted at rest; that is a later decision for James.
