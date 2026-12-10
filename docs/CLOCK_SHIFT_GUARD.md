# Wall-Clock Shift Test Guard (`+30` Days, `kittrial-5bb.681`)

This guard catches calendar clock bombs — tests or product paths that silently pass today and start failing weeks later because a hard-coded date ages past a retention/deadline window (such as `BASE_NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)` at `tests/test_waits.py:29` when compared against an uninjected wall clock).

## Mechanism

- **Pure-Python shim (`tools/clock_shift/sitecustomize.py`):** activates only when `tools/clock_shift` is on `PYTHONPATH` and `KITTRIAL_CLOCK_SHIFT_DAYS` is a non-zero finite number. Invalid values (`abc`, `nan`, `inf`) fail closed at interpreter startup (`sys.exit(2)`).
- **Patched APIs:** `time.time`, `time.time_ns`, `time.gmtime(secs=None)`, `time.localtime(secs=None)`, `time.strftime(fmt, t=None)`, `time.ctime(secs=None)`, `datetime.date.today()`, `datetime.datetime.now(tz=None)`, `datetime.datetime.today()`, `datetime.datetime.utcnow()` (implemented without deprecated `utcfromtimestamp()`).
- **Never patched:** `time.monotonic`, `time.monotonic_ns`, `time.perf_counter`, `time.perf_counter_ns`, `time.process_time`, `time.thread_time`, `time.sleep`, `os.stat` `st_mtime`, or any compiled binary (`dolt`, `bd`, `git`, `openssl`). `LD_PRELOAD` is never used.
- **Per-child activation proof:** `tools/clock_shift_run.py` passes a private `0700` directory in `KITTRIAL_CLOCK_SHIFT_PROOF_DIR`. Each shifted Python interpreter atomically writes `<pid>-<start_ns>.json`. If the direct module child PID has no valid marker matching `--days` and the expected delta (`±5s`), the runner fails closed as `SHIM_NOT_ACTIVE` (exit `1`), even if `unittest` exited `0`.
- **Forced-command bridge:** `ssh_forced_command.py:224-238` continues stripping `PYTHONPATH` and shift variables. For real-bd acceptance tests, `tests/test_coordinator_acceptance_real_bd.py:175-186` writes opt-in `HOME/clock_shift.json` when `KITTRIAL_CLOCK_SHIFT_DAYS` is set, and `tests/endpoint_python.py:1-25` re-injects `PYTHONPATH`, `KITTRIAL_CLOCK_SHIFT_DAYS`, and `KITTRIAL_CLOCK_SHIFT_PROOF_DIR` before `os.execvpe`.

## Child-Flag Matrix (`-E`, `-I`, `-S`)

- **`-E` / `-I` children** ignore `PYTHONPATH` and cannot load `sitecustomize.py`. Three test modules that actually launch `-E` or `-I` children are explicitly listed in `excluded_flag_paths` in `tools/clock_shift/modules.json`:
  - `tests.test_bound_keys_only` (`tests/test_bound_keys_only.py:527`, `-E -s`)
  - `tests.test_context_find_endpoint` (`tests/test_context_find_endpoint.py:473, :493`, `-I`)
  - `tests.test_interfaces_install_618` (`tests/test_interfaces_install_618.py:472, :483`, `-I`)
- `tests.test_ssh_forced_command` launches no `-E` child (`:421` only asserts a constant) and remains in the shifted `fast` tier.
- **`-S` children** skip `import site` (0 subprocess invocations in the repository); if a guarded module ever suppressed activation via `-E`, `-I`, or `-S`, the activation proof fails closed as `SHIM_NOT_ACTIVE`.

## Real-Clock Readers the Shim Cannot Patch

1. **OpenSSL / C TLS certificate validity** (`http_client.py:209`, `http_service.py:19998-20044`, `office_service.py:266, :503`, `task_files.py:1570`): verified in C against real OS time, while `office_service.start_warnings()` (`office_service.py:326-337`) compares `certificate_window(cert)` against Python `time.time()`.
2. **`dolt` and `bd` timestamps** (`endpoint.py:209, :229, :283, :411, :568, :4024, :4154`; `native.py:206-240`): compiled Go binaries always write real-clock `created_at` (`T0`), making fresh records appear `+30` days old to shifted Python (`tests/test_waits_real_bd.py:134-140, :417`, `tests/test_lanes_real_bd.py:140-175`).
3. **Kernel filesystem `st_mtime` vs shifted `time.time()`:**
   - `coordination.py:176, :191` (`now - info.st_mtime < min_age_seconds`)
   - `read_cache.py:399` (`HISTORY_MAX_AGE = 24 * 3600`), `:410` (`now = time.time()`), `:418` (`st_mtime`), `:425` (`now - mtime > HISTORY_MAX_AGE`)
   - `review_standards.py:1351, :1380, :1392, :1414` (`now_val - st.st_mtime >= STAGED_TTL_SECONDS`)
   - `task_files.py:864, :875` (`info.st_mtime < cutoff`); `:1260, :1281` and `:1337, :1381, :1389` (`now_seconds - ...st_mtime > STALE_SECONDS`)
   - `admin.py:6835` (`mtime = source_json.stat().st_mtime`), `:6910` (`now = time.time()`), `:7010` (`_age_text(now - when)`)

## Classification & Allowlist Rules

For each module, `tools/clock_shift_run.py` runs:
1. **S1 (shifted):** verifies activation proof; timeout kills the process group (`TIMEOUT`); missing proof fails closed (`SHIM_NOT_ACTIVE`); pass -> `OK` (unless an allowlist entry is stale -> `STALE_ALLOWLIST`).
2. **U1 (unshifted, only when S1 fails):** strips `tools/clock_shift` from `PYTHONPATH` and unsets `KITTRIAL_CLOCK_SHIFT_DAYS` / `KITTRIAL_CLOCK_SHIFT_PROOF_DIR`. Failures present in both S1 and U1 -> `PREEXISTING_FAILURE`.
3. **S2 (shifted confirmation, only when shift-only failures exist):** fails S1, passes U1, fails S2 -> `CLOCK_BOMB` (or `ALLOWLISTED_BOMB` if every confirmed test method ID is in `tools/clock_shift/allowlist.json` with a non-empty `reason` and `added_in`). Fails S1, passes U1, passes S2 -> `FLAKY` (exit `0` by default, exit `1` with `--fail-on-flaky`).

Per-test opt-outs in `tools/clock_shift/allowlist.json` require full method IDs (`module.Class.test_method`), non-empty `reason`, and `added_in`. Nonexistent IDs or entries that pass shifted trigger `STALE_ALLOWLIST` (exit `1`).

## Manifest Inventory & AST Drift Guard

`tools/clock_shift/modules.json` classifies all **45** AST wall-clock readers across `*.py`, `tools/**/*.py` (excluding `tools/clock_shift/`), and `reports/**/*.py` (**28** direct compare covered, **15** `stamp_only_wall_clock`, **2** `manual_probes`), plus **3** indirect compare modules (`host_notes.py`, `invites.py`, `owner_facts.py`), and **3** `excluded_flag_paths` (`tests.test_bound_keys_only`, `tests.test_context_find_endpoint`, `tests.test_interfaces_install_618`). `tools/authority_audit_check.py:121` is an explicit-argument formatter (`time.gmtime(oldest)`), not a wall-clock reader.

`tests/test_clock_shift_guard.py` runs in `tests/run_ci.py` on every CI push/PR and fails if any new wall-clock reader is added to root, `tools/`, or `reports/` without classifying it in `tools/clock_shift/modules.json`.

## CI Job

`.github/workflows/tests.yml` runs a dedicated Linux job `clock-shift` beside `unit` (and `release` requires `needs: [unit, clock-shift]`):

```sh
python -X utf8 tools/clock_shift_run.py --days 30 --tier fast --portable --module-timeout 240 --total-budget 600
```

## Coordinator Batch-Runner Step & Release Checklist

Ownership: the **kittrial coordinator** owns the release batch-suite step (not product code).

### Coordinator batch-runner command (on goomba)

Any `--tier full` or extended run on goomba MUST go through `suite-slot.sh` with `nice -n 10` and `OMP_NUM_THREADS=1`:

```sh
OMP_NUM_THREADS=1 bash /data/scratch/suite-slots/suite-slot.sh \
  nice -n 10 python3 -X utf8 tools/clock_shift_run.py \
  --days 30 --tier full --module-timeout 600 --total-budget 5400
```

### Release Checklist (Wall-Clock Shift Gate)

Before cutting or tagging a release:
1. Confirm GitHub Actions `unit` (all 4 OS/Python matrix jobs) and `clock-shift` (Linux Tier 1 portable) are green.
2. Run the full `+30`-day shift sweep (`--tier full`) through `bash /data/scratch/suite-slots/suite-slot.sh` with `ORCHESTRA_BD_BIN` pointing at the pinned `bd` binary (and isolated `HOME`/`TMPDIR`).
3. Verify zero `SHIM_NOT_ACTIVE`, `TIMEOUT`, `BUDGET_EXCEEDED`, `STALE_ALLOWLIST`, or `PREEXISTING_FAILURE` statuses.
4. Triage every `CLOCK_BOMB`: fix real date-window bugs before release, or record verified kernel-`st_mtime` / real-`bd` false positives with exact method IDs, `reason`, and task ID in `tools/clock_shift/allowlist.json`.
5. Review any `ALLOWLISTED_BOMB` or `FLAKY` warnings in the summary before tagging.
