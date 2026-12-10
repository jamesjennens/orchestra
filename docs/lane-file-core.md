# Lane-file watch (kittrial-5bb.678): what is built, and what is not

Status after build round 4, on `work/k678` from `5f8c1714`. The design is `PLAN-678-r7.md`. This note records only
what the code and tests in this branch do. Round-by-round evidence is in the REPORT files of each round.

## Built and tested

| Area (plan section) | Code | Tests |
|---|---|---|
| Helper: roots and owner checks, pin verb, bounded hashing, deadlines (4.2, 4.3, 4.6) | `lane_file_helper.py` | `test_j02678_lane_file_core`, `_hashing` |
| Helper: discovery listing, depth 2, `max_entries` 2,000 (tighten-only), root identity (7.2, 7.4) | `lane_file_helper.py` | `test_j02678_lane_file_discover` |
| Identity tuple, the ten v1 kinds, pin latch and two-phase tick (2.2, 4.2, 7.1) | `lane_file_policy.py` | `test_j02678_lane_file_core` |
| Registration shape, overlap, generations (2) | `lanefile/registry.py` | `test_j02678_lane_file_registry` |
| Byte shares and the priority rotation (8.2) | `lanefile/allocator.py` | `test_j02678_lane_file_allocator` |
| Trusted writer: intent, comment, commit under the project lock; recovery; the in-process port (5) | `lanefile/writer.py` | `test_j02678_lane_file_writer`, `_writer_audit` |
| Ops grant kind, grant reader, PM standing (7.1, S1 page sections 2-3) | `reserved_comments.py`, `lanefile/grants.py`, `lanefile/pm_standing.py`, `http_service.py` | `test_j02678_reserved_grant`, `_lane_file_grants`, `_pm_standing`, `_ops_writer_route` |
| Durable ops spool, closed lines, fixed detail codes (7.1, 7.5) | `lanefile/spool.py` | `test_j02678_ops_reader` |
| Independent reader, health, delivery modes, ops move input (7.1, 7.6) | `lanefile/ops_reader.py` | `test_j02678_ops_reader` |
| Event model: routing, baseline, kinds, deadlines, unregistered scan, state, lock (6.1, 7.2-7.5, 7.7) | `lanefile/events.py` | `test_j02678_lane_file_events` |
| Routing into the move input, `--mine`, coordinator wait and fingerprint (5.4, 6.3-6.7) | `lanefile/routing.py`, `work.py`, `lanes.py`, `waiting.py`, `client.py`, `http_service.py` | `test_j02678_routing` |
| Argv and sudo constant, helper pin before launch, lane account map, reserved event kind (9, 10, 11.3) | `lanefile/argv.py`, `lanefile/account_map.py`, `reserved_comments.py` | `test_j02678_watcher_static` |

## Off in production until deploy configuration or S1

- `lanefile.routing.WRITER_ACTOR` is None, so no lane-file event counts. The deploy names it (G6).
- `ApiHandler._ops_task_for` returns None, so no writer is admitted on any task (Q-R3-4).
- No comment acknowledges an event and no notice is posted: the 6.2 authority record is deferred to S1
  (decision .696). The reader runs in `hold` mode (ANSWERS-678-build-r4 Q-R4-1 (b)) and the board shows
  `ops-undelivered`; events stay open (`ack-unverified`).
- `create_grant` and `revoke_grant` raise NotImplementedError (admin command, deferred to S1).

## Not built

- The watcher run loop on koopa: the per-account orchestration of 8.1 and the cursor of 8.4. The PM trimmed them
  from round 4. The pieces it calls are built: the argv, the pin check, the allocator, the tick latch, the event
  model, the spool and the reader.

## Deviations from the plan

- Directories are opened `O_PATH` (search permission), not `O_RDONLY` (round 1). The account is "other" on
  `/data/scratch` (`0751`).
- The watcher's state is kept in `<project>/.lane-file-state/`, not `.lane-file-events/state/`, because the 5.3
  reader refuses any non-event file in the journal directory. The journal's temp files are in
  `<project>/.lane-file-events.tmp/` for the same reason.
