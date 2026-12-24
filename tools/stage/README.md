# Staging a folder for a lane

Programs to **copy and run**, as `tools/wake/` and `tools/nudge/` are: not a service the kit runs. Run them
as the account that looks after the lanes (the PM). They need Python 3.10 or newer and no packages. The lane
side must be Linux with GNU coreutils, findutils and tar.

## `stage.py`: stage

    python3 stage.py task --user U --task N SRC
    python3 stage.py into --user U --dest D [--keep-stage S] SRC

`task` makes `work/N` in U's home folder, with `in/` (the staged files, read-only), `work/tmp/` and `out/`.
`into` makes the one folder D. Both reach the lane through `sudo -n -H -u U`, which finds its home folder.

- **SRC is only read.** The program works on its own copy, so a read-only source is fine.
- **One sums file arrives:** `SHA256SUMS.stage`, over every file. SRC's own top-level `SHA256SUMS` stays
  behind: it must verify if it is there, and `--require-sums` makes a missing one an error. Nested files with
  either name are ordinary inputs: they arrive and are listed. So a brief should say "check
  SHA256SUMS.stage", and the folder passes rule L1 of `tools/stage_lint.py`.
- **All or nothing.** The files go into a partial folder beside the destination, are checked there, and only
  then get the final name. A destination that already exists is a CLASH and is not touched.
- **On failure** the exit code is not 0, stdout is empty and the reason is on stderr. A partial folder that
  is left in the lane's home is named there. The program never deletes in a lane's home: you remove it. A
  retry does not need that, as it uses a new partial name.
- **Refused:** symbolic links, devices and the like, names with a control character or a backslash,
  unreadable files, and a source with no files.
