# Staging a folder for a lane

Programs to **copy and run**, as `tools/wake/` and `tools/nudge/` are: not a service the kit runs. Run them
as the account that looks after the lanes (the PM). They need Python 3.10 or newer and no packages. The lane
side must be Linux with GNU or uutils coreutils, and GNU findutils and tar.

**What is assumed.** The lane accounts are our own and don't attack the tool. One person or one coordinator writes in a receipt folder at a time. The receipt's owner is trusted.

## `stage.py`: stage

    python3 stage.py task --user U --task N --receipt R SRC
    python3 stage.py into --user U --dest D --receipt R [--keep-stage S] SRC

`task` makes `work/N` in U's home folder, with `in/` (the staged files, read-only), `work/tmp/` and `out/`.
`into` makes the one folder D, which must lie below U's home folder (relative to it, or absolute). Both reach
the lane through `sudo -n -H -u U`, which finds its home folder.

- **SRC is only read.** The program works on its own copy, so a read-only source is fine. Without
  `--keep-stage` that copy lies in the scratch folder of Python (`TMPDIR`, or else `/tmp`): when that is inside SRC, the
  run is refused before anything is made.
- **One sums file arrives:** `SHA256SUMS.stage`, over every file. SRC's own top-level `SHA256SUMS` stays
  behind: it must verify if it is there, and `--require-sums` makes a missing one an error. Nested files with
  either name are ordinary inputs: they arrive and are listed. So a brief should say "check
  SHA256SUMS.stage", and the folder passes rule L1 of `tools/stage_lint.py`.
- **All or nothing.** The files go into a partial folder beside the destination, are checked there, and only
  then get the final name. A destination that already exists is a CLASH and is not touched.
- **On failure** the exit code is not 0, stdout is empty and the reason is on stderr. A partial folder that
  is left in the lane's home is named there. The program never deletes in a lane's home: you remove it. A
  retry does not need that, as it uses a new partial name. Missing folders above the destination are made by the
  first call, and they too stay when a later call fails (for `pm_deliver.py push` as well). They are not named.
- **One empty folder may land behind a link.** If the far account swaps a folder on the way for a link while the
  first call makes the missing ones, one empty folder can be made where the link leads. The run is then
  refused, and no file is copied.
- **Refused:** symbolic links, devices and the like, names with a control character or a backslash,
  unreadable files, and a source with no files.
- **Nothing lands outside the home folder.** On the lane side, a destination outside the home folder (by
  physical path, `cd -P`), or one with a symbolic link anywhere between the home folder and it, is refused at
  the first call, before anything is made or unpacked. If the lane puts a link in place of the partial
  folder (or its `in/`) later, the last call refuses it: the run fails with no receipt, and whatever the
  lane left under the final name is named on stderr for you to look at. A home folder that is itself reached through a link is
  fine: paths are taken by their physical form, and that is what the output line and the receipt name.

- **Every check there has 600 seconds, and so has the whole copy** (for `pm_deliver.py` too). After that the run
  is refused and names the check or the copy, and the partial folder. A very large folder, or a slow line, may
  need more for the copy: raise the constant `COPY_LIMIT` in `stagelib.py`. What was started there may still be
  running, so look before you remove a partial folder: a last check that was only slow can still give the folder
  its final name, but there is no receipt for it.
- **Once the folder has its final name,** a stage that still fails (its own copy cannot be removed, the receipt or the
  line on stdout cannot be written) names that folder and says that there is no receipt for it. A receipt that
  was written already is voided. The next stage of the same name is then a CLASH until you remove the folder.
- **Send stderr to a file, not into a pipe.** What still runs after that limit keeps our stderr open. A caller
  that reads stderr through a pipe (`2>&1 | tee`, `capture_output=True`) then waits until that sudo or ssh
  exits, long after the program itself has ended.
- **The last call compares paths, not contents, at the rename.** An account that can write in the parent of
  the destination, its own, can put another real folder in the place of the checked one just before the rename.
  The stage then reports success. `stage.py type` checks the contents again and refuses, as they do not match the
  receipt. `pm_deliver.py push` has no such gate: it can report success for a folder that was swapped. If
  you do not trust the far account, look there afterwards: `SHA256SUMS` must have the digest that `push` printed,
  and `sha256sum -c --strict SHA256SUMS` must pass.

## `stage.py type`: the gate before the typing step

    python3 stage.py type --user U --dest IN --receipt R -- TYPER ARGS...

An exit code is lost under `;`, in a pipe into `tail`, and where the shell suspends `set -e`. So a stage also
writes a **receipt** at R, last of all. An older one is renamed to `R.void` first of all, before any other
check, so a run that is refused for whatever reason (a bad task name, say) leaves no R. Only a usage error
(exit 2) or a `--receipt` that is itself refused leaves an older R as it was: see below. The gate runs TYPER only if R is there, names this user and this folder, and the folder still has
exactly the staged files, read as the lane. IN must lie below U's home folder, neither it nor a folder on the way
may be a symbolic link (a home folder that is itself reached through one is fine), and its physical path must
be the one in the receipt. It then renames R to `R.used`, so a receipt works once, and passes TYPER's exit code on. It takes neither `R.used` nor `R.void` as its
`--receipt`. Otherwise TYPER never starts. IN is `work/N/in` after `task`, and D after `into`.

**A refusal by `type` keeps R.** A second `type` asks everything again, so R can type only the folder it was made
for, with the content that was checked. A slip in `--user` or `--dest` therefore costs no new stage.

**The gate checks its own `--user` and `--dest`.** It does not know to whom TYPER types: give TYPER the same lane.

A typer that is called directly skips the gate. R is never written over a file that is not a receipt.

## `stagein.sh`: for scripts that call `stagein SRC S U D`

    . KIT/tools/stage/stagein.sh
    stagein SRC S U D && python3 KIT/tools/stage/stage.py type --user U --dest D --receipt S.receipt -- TYPER ARGS...

The function runs `stage.py into` in a subshell. It changes none of the caller's variables, nor its folder or
shell options, and a failure is its exit status, never an `exit` of the caller. S is the checked copy on this
side: it must not exist yet, but the folder it lies in must be there, as that also holds the receipt. S is kept
after a good stage and is removed after a failed one. Trailing slashes on S are dropped, and an S that names no
new folder (empty, `.`, `..`, `/`) is refused before anything runs. The same holds for `--keep-stage`, and the
receipt may not lie inside that folder.

`stage.py` checks `--receipt` first. If that argument is itself refused (empty, inside SRC, not a receipt, in a
folder that is not there or cannot be written, `.` or `..`, or a name that ends in `/`, `.used` or `.void`),
nothing changes, and a receipt that is there stays. Otherwise an older receipt there becomes `R.void`, and only
then is anything else checked. If `R.void` is there and is no receipt, it is left alone and the older R is
removed. R is also removed when it cannot be renamed (a full disk, say). If that fails too, the run is refused
and says that R may still be usable. Every argument is checked before any folder is made, and a run refused
later removes every folder it made on this side. A refusal by `stagein` itself (the count of arguments, S,
`KIT_STAGE_DIR`) comes before `stage.py` runs, so it leaves an older `S.receipt` as it is: join the gate with
`&&`, as above.

The folder of R is never made, however it is spelled: a misspelled one would get the new receipt while an older
one in the right folder stays usable. Only missing folders above `--keep-stage` are made.

**A usage error touches nothing.** When the command line itself is refused (exit 2: a misspelled command such as
`tsak`, a misspelled option, a missing value), `stage.py` changes no file, calls no sudo and says, as its last
line:

    stage.py: usage error: nothing was changed. A receipt that was already at --receipt is still usable; run stage and type joined with &&.

That older receipt can still type only the folder it was made for, with the content it was checked with, and
once. So **join stage and type with `&&`**, never with `;`: then nothing is typed after any refusal.

Source the file by its absolute path. In a shell other than bash, set `KIT_STAGE_DIR` to this folder first: without it the
function says so and runs nothing. Any count of arguments but 4 is refused with exit 2, so a name with a
space that was not quoted cannot slip by.

## `pm_deliver.py pull`: copy a lane's delivery

    python3 pm_deliver.py pull --host H --user LANE --out OUTDIR --marker DONE-X --to deliveries/NAME

(`pm-deliver.sh` runs the same program.) Always in this order:

1. ssh call A, as the lane: the marker is there, there are only files and folders, no file has a second name
   (a hard link), every name is UTF-8 and none holds a control character or a backslash, every line of SHA256SUMS is a plain
   line with a relative name that stays in the folder (no `/...`, no `..`, no escaped line), and only then
   `sha256sum -c --strict SHA256SUMS` passes. It answers in fixed lines. **Any other byte is a refusal**, so a login script that
   prints on that host stops the copy here.
2. ssh call B: `sudo -n -u LANE tar -C OUTDIR -cf - .` and nothing else. Never add an `echo` or a check to it.
3. The stream must be one whole archive with only zeros after it. Tar readers pass over stray bytes between
   two members or at the end without an error, so a reader that trusts tar can lose files.
4. What arrived must be what call A checked, the marker must be among it, and SHA256SUMS must list every file
   but itself and the marker. For a file you know about, add `--allow-unlisted NAME`.
5. The lane's sums become `SHA256SUMS.lane`, a new `SHA256SUMS` covers every file at every depth, the folder
   is made read-only and gets its final name. The one line on stdout gives the first 8 characters of its digest.

The folder that holds NAME may not be, or pass through, a symbolic link, and `--to` may not have a `..` in it.
On failure there is no NAME, stdout is empty and the reason is on stderr. A partial folder that is left beside
it is named there, for you to remove. Links are refused, also hard links: a lane delivers plain files. Call A
refuses those, so nothing is copied for them.

## `pm_deliver.py push`: copy a locked delivery to another host

    python3 pm_deliver.py push --host H --from deliveries/NAME --to inbox/NAME

The folder's `SHA256SUMS` must verify and list every other file, as `pull` leaves it. Three ssh calls, as the
ssh account itself, without sudo: is `--to` free, `tar -xf -` and nothing else, then check, make read-only and
rename. A failed partial folder stays on that host and is named on stderr.

**Where a destination may lie:**

| Command | `--to` or destination |
|---|---|
| `stage.py task`, `stage.py into` | only below the lane's home folder, relative or absolute |
| `pm_deliver.py push` | relative: below the home folder there. Absolute: anywhere, for drop folders such as a review area |

No folder on the way may be a symbolic link, for any of them. For an absolute `--to` outside the home folder
that holds from `/` down: the path given must be the physical path. Folders that are missing on the way are
made, so check the spelling.

## Moving from hand-written scripts

Where a script staged with one line and typed with the next (here for the lane `$L`, the task `$J`, the
message file `$F` and your typer `type.sh`):

    R=~/stages/$J.receipt
    python3 KIT/tools/stage/stage.py task --user "$L" --task "$J" --require-sums --receipt "$R" ~/stages/"$J" || exit 3
    python3 KIT/tools/stage/stage.py type --user "$L" --dest "work/$J/in" --receipt "$R" -- bash type.sh "$L" "$F"

No `chmod` and no `sha256sum -c` is needed before the first line: it does both on its own copy.
