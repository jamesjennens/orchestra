# Office Orchestra on two machines

- **WILL DO:** bring office Orchestra back on the office Linux desktop from the copy taken on 12-21, and keep a stopped spare copy on a second machine, refreshed every hour.
- **WON'T DO:** touch capture, reference data, the desk PCs or any other service. It changes no firewall or IT setting without his separate yes.
- **HE'LL SEE:** the Orchestra web page with his projects as they were in the copy. One agent's VS Code Bridge connects. A one-line status on the spare machine shows "spare: last copy hh:mm, stopped".

This folder holds `orc.sh`, the office helper script. It sits beside the office release file (`orchestra-office-*.tar.gz`, its `.sha256`, and `office_release.py`) on each machine. The two machines are called **the primary** (which runs the service) and **the spare** (which holds copies, with its service stopped).

## Settings

The first run of `sh orc.sh` writes `orc.conf` beside it, with defaults, and stops. Read it and change what is wrong.

- `GITDIR` is empty by default. Leave it empty when `git` is already on PATH. Otherwise set it to the folder that holds git on that machine. No default folder is shipped.
- `SPARE` (primary only) is the ssh name of the spare. `SPARE_ORC` is the path of `orc.sh` on the spare. Both are empty by default, and `ship` refuses until both are set.

## Shipping copies to the spare

`sh orc.sh ship`, on the primary, while the service runs:

1. `admin.py backup --all` backs up every project and the web-state pair.
2. `admin.py backup-status --require-complete` checks the set. If any project is not complete, nothing is shipped, and the project is named.
3. `admin.py backup-copy` copies the complete set into a staging folder. Any skipped project stops the ship, and is named.
4. `orc.sh` writes `SHA256SUMS` over every file in the copy, and sends the folder over ssh to the spare (`sh orc.sh receive STAMP` there).
5. The spare checks the checksums and that the file list matches. It then keeps the copy under `copies/STAMP` and deletes the copies beyond the newest 48, each by its exact name.

Every copy holds the web-state pair, which holds password and credential hashes. Copies are kept mode 0700 and 0600, under the spare user's own folder.
