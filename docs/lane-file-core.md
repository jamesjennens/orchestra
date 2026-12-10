# Lane-file core (jjbp-j02.678): what is built, and what is not

Status: **partial build**, 4 commits on `work/k678` from `5f8c1714`. The full design is
`PLAN-678-r7.md`. This note records only what the code and tests in this branch do.

## Built and tested

- `lane_file_helper.py`: `LANE_READ_SOURCE`, the read-only helper that the watcher will run
  on goomba through `sudo -n -u <account>`. It has two verbs: `pin` (roots check only) and
  `run` (boundary and owner checks on the requested roots). It does not yet hash files,
  discover names, or read directories. Its sha256 is not yet pinned in any config.
- `lane_file_policy.py`: the identity tuple (credential requires `agent_id`; `credential_id`
  is never matched), the ten closed notice kinds with fixed detail codes, and the watcher
  tick: a pin mismatch cancels in-flight runs, discards the tick's replies, latches across
  ticks, and only a probe reporting `ok-pin` clears the latch.
- `tests/test_j02678_lane_file_core.py`: 50 tests, including error injection on every
  fail-closed site listed in `REPORT-678-build.md`.

## Not built (see REPORT)

- The kit integration: the `ops_task` writer grant as a reserved comment kind in
  `reserved_comments.py`, the `tasks_comment` branch in `http_service.py`, the authority
  record, the identity matching in `http_auth.py` and `briefing.py`.
- Registration, the admin command, the trusted writer and journal, routing and projection in
  `waiting.py` and `briefing.py`, the ops reader, the allocator and cost controls, the
  watcher process on koopa, and the two-uid and root-owned checks, which only a deploy can prove.

## Deviation from the plan

Directories are opened `O_PATH` (search permission), not `O_RDONLY`. The account is "other"
on `/data/scratch` (`0751`), and an `O_RDONLY` directory open needs read permission there.
`O_PATH` keeps `O_NOFOLLOW` and `O_DIRECTORY`. The plan's 4.2 step 1 should say so.
