# Wall-Clock Shift Test Guard (`+30` Days, `kittrial-5bb.681`)

This guard catches calendar clock bombs — tests or product paths that silently pass today and start failing weeks later because a hard-coded date ages past a retention/deadline window (such as `BASE_NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)` at `tests/test_waits.py:29` when compared against an uninjected wall clock).

## Mechanism

- **Pure-Python shim (`tools/clock_shift/sitecustomize.py`):** activates only when `tools/clock_shift` is on `PYTHONPATH` and `KITTRIAL_CLOCK_SHIFT_DAYS` is a non-zero finite number. Invalid values (`abc`, `nan`, `inf`) fail closed at interpreter startup (`sys.exit(2)`).
- **Patched APIs:** `time.time`, `time.time_ns`, `time.gmtime(secs=None)`, `time.localtime(secs=None)`, `time.strftime(fmt, t=None)`, `time.ctime(secs=None)`, `datetime.date.today()`, `datetime.datetime.now(tz=None)`, `datetime.datetime.today()`, `datetime.datetime.utcnow()` (implemented without deprecated `utcfromtimestamp()`).
- **Never patched:** `time.monotonic`, `time.monotonic_ns`, `time.perf_counter`, `time.perf_counter_ns`, `time.process_time`, `time.thread_time`, `time.sleep`, `os.stat` `st_mtime`, or any compiled binary (`dolt`, `bd`, `git`, `openssl`). `LD_PRELOAD` is never used.
- **Per-child activation proof:** `tools/clock_shift_run.py` passes a private `0700` directory in `KITTRIAL_CLOCK_SHIFT_PROOF_DIR`. Each shifted Python interpreter atomically writes `<pid>-<start_ns>.json`. If the **direct** unittest child PID has no valid marker matching `--days` and the expected delta (`±5s`), the runner fails closed as `SHIM_NOT_ACTIVE` (exit `1`), even if `unittest` exited `0`. Child processes launched by a test with `-E`, `-I`, `-S`, or a stripped `PYTHONPATH` bypass `sitecustomize.py` and run on real time without triggering `SHIM_NOT_ACTIVE` on the parent PID; any such standalone paths in the tiers are explicitly declared below as unshifted nested coverage.
- **Forced-command bridge:** `ssh_forced_command.py:224-238` continues stripping `PYTHONPATH` and shift variables. For real-bd acceptance tests, `tests/test_coordinator_acceptance_real_bd.py:175-186` writes opt-in `HOME/clock_shift.json` when `KITTRIAL_CLOCK_SHIFT_DAYS` is set, and `tests/endpoint_python.py:1-38` re-injects `PYTHONPATH`, `KITTRIAL_CLOCK_SHIFT_DAYS`, and `KITTRIAL_CLOCK_SHIFT_PROOF_DIR` before handing off (`os.execvpe` on POSIX, `subprocess.run` on Windows).

## Child-Flag Matrix (`-E`, `-I`, `-S`) & Unshifted Nested Paths

- **`-E` / `-I` children** ignore `PYTHONPATH` and cannot load `sitecustomize.py`. Three test modules that actually launch `-E` or `-I` children are explicitly listed in `excluded_flag_paths` in `tools/clock_shift/modules.json`:
  - `tests.test_bound_keys_only` (`tests/test_bound_keys_only.py:527`, `-E -s`)
  - `tests.test_context_find_endpoint` (`tests/test_context_find_endpoint.py:473, :493`, `-I`)
  - `tests.test_interfaces_install_618` (`tests/test_interfaces_install_618.py:472, :483`, `-I`)
- `tests.test_ssh_forced_command` launches no `-E` child (`:421` only asserts a constant) and remains in the shifted `fast` tier.
- **`-S` children** skip `import site` (0 subprocess invocations in the repository); if the direct module child suppresses activation via `-E`, `-I`, or `-S`, the runner fails closed as `SHIM_NOT_ACTIVE`. Because the runner only verifies the direct unittest child PID (plus any children that load the shim), a **nested** `-S` or `PYTHONPATH`-stripped child inside a passing test runs on real time unless verified explicitly.
- **Explicit UNSHIFTED nested coverage (`unshifted_nested_paths` in `tools/clock_shift/modules.json`):** two extended-tier modules strip `PYTHONPATH` when spawning standalone `client.py` to preserve import isolation (parent unittest and in-process HTTP service remain shifted; the nested `client.py` subprocess runs on real time):
  - `tests.test_standalone_client_wait` (`tests/test_standalone_client_wait.py:489, :509`)
  - `tests.test_coordinator_http_wait` (`tests/test_coordinator_http_wait.py:523`, `assert_standalone_fact`)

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
2. **U1 (unshifted, only when S1 fails):** strips `tools/clock_shift` from `PYTHONPATH` and unsets `KITTRIAL_CLOCK_SHIFT_DAYS` / `KITTRIAL_CLOCK_SHIFT_PROOF_DIR`. Failures present in both S1 and U1 -> `PREEXISTING_FAILURE`. Every remaining S1 failure must show affirmative terminal success from the direct runner in U1 before any exemption or transient classification is allowed; a crashed or incomplete U1 fails closed as `CONFIRMATION_FAILED` (exit `1`).
3. **S2 (shifted confirmation, only when shift-only failures are affirmatively passed by U1):** fails S1, affirmatively passes U1, fails S2 -> `CLOCK_BOMB` (or `ALLOWLISTED_BOMB` if every confirmed test method ID is in `tools/clock_shift/allowlist.json` with a non-empty `reason` and `added_in`). Fails S1, affirmatively passes U1, and achieves terminal direct-runner success in S2 -> `FLAKY` (exit `0` by default, exit `1` whenever `--fail-on-flaky` is set and any flaky test is recorded, even alongside `ALLOWLISTED_BOMB`). If S2 crashes, skips (in `setUp` or a `subTest`), exits early via `os._exit(0)`, or finishes without terminal direct-runner success for every unconfirmed test, the runner fails closed as `CONFIRMATION_FAILED` (exit `1`).

Per-test opt-outs in `tools/clock_shift/allowlist.json` require full method IDs (`module.Class.test_method`), non-empty `reason`, and `added_in`. Nonexistent IDs, orphan entries on `--tier full` sweeps, or entries that pass shifted trigger `STALE_ALLOWLIST` (exit `1`). Invalid manifest/allowlist schemas or unreadable/missing target modules exit `2`.

## Manifest Inventory & AST Drift Guard

`tools/clock_shift/modules.json` classifies all **45** direct AST stdlib wall-clock readers across `*.py`, `tools/**/*.py` (excluding `tools/clock_shift/`), and `reports/**/*.py`:
- **28** `direct_compare_covered` (direct stdlib wall-clock comparisons),
- **1** direct-stamp AST reader with indirect service-clock comparison (`http_service.py`: `:817` direct `claiming.set_at` stamp, plus attention handler reading `self.service._now()` at `:12697` and comparing against stored note `due_at` at `:12747`, covered by `tests.test_coordinator_notes` at `tests/test_coordinator_notes.py:162`),
- **14** pure `stamp_only_wall_clock`,
- **2** `manual_probes`.

Separately, **4** modules perform **indirect service-clock comparisons** (`indirect_service_clock_compares`: `host_notes.py`, `http_service.py`, `invites.py`, `owner_facts.py`, where only `http_service.py` also appears in the 45-file direct AST set). Manifest tiers cover **32** `fast` modules (including `tests.test_588_r4`, `tests/test_588_r4.py:72`) and **57** `extended` modules (including `tests.test_agent_scope_followups`, `tests/test_agent_scope_followups.py:84, :459-470`, and `tests.test_changes_since_checkpoint`, covering `read_cache.py:425`), alongside **3** `excluded_flag_paths` (`tests.test_bound_keys_only`, `tests.test_context_find_endpoint`, `tests.test_interfaces_install_618`) and **2** `unshifted_nested_paths` (`tests.test_standalone_client_wait`, `tests.test_coordinator_http_wait`). `tools/authority_audit_check.py:121` is an explicit-argument formatter (`time.gmtime(oldest)`), not a wall-clock reader. Other test files outside the manifest tiers that contain wall-clock helper/fixture reads are omitted from default sweeps to keep CI and coordinator release budgets bounded; `tests/test_clock_shift_guard.py` guards product/tool/report source drift in `tests/run_ci.py` on every CI push/PR.

## CI Job

`.github/workflows/tests.yml` runs a dedicated Linux job `clock-shift` beside `unit` (and `release` requires `needs: [unit, clock-shift]`):

```sh
python -X utf8 tools/clock_shift_run.py --days 30 --tier fast --portable --module-timeout 240 --total-budget 600
```

## Coordinator Batch-Runner Step & Release Checklist

Ownership: the **kittrial coordinator** owns the release batch-suite step (not product code).

### Coordinator batch-runner command (on a shared host)

Any `--tier full` or extended run on a shared host MUST go through the kit's heavy-run gate, `helper/heavy-run.sh`, with `OMP_NUM_THREADS=1`. The gate takes one of the installation's slots and runs the command at `nice -n 10`; its settings are described at the top of the script:

```sh
OMP_NUM_THREADS=1 HEAVY_RUN_DIR=<your slot directory> bash helper/heavy-run.sh \
  python3 -X utf8 tools/clock_shift_run.py \
  --days 30 --tier full --total-budget 9000
```

(Omitting `--module-timeout` preserves per-module manifest timeouts such as `900s` for `tests.test_http_state_restore_truth`.)

### Release Checklist (Wall-Clock Shift Gate)

Before cutting or tagging a release:
1. Confirm GitHub Actions `unit` (all 4 OS/Python matrix jobs) and `clock-shift` (Linux Tier 1 portable) are green.
2. Run the full `+30`-day shift sweep (`--tier full`) through `HEAVY_RUN_DIR=<your slot directory> bash helper/heavy-run.sh` with `ORCHESTRA_BD_BIN` pointing at the pinned `bd` binary (and isolated `HOME`/`TMPDIR`).
3. Verify zero `SHIM_NOT_ACTIVE`, `CONFIRMATION_FAILED`, `TIMEOUT`, `BUDGET_EXCEEDED`, `STALE_ALLOWLIST`, or `PREEXISTING_FAILURE` statuses.
4. Triage every `CLOCK_BOMB`: fix real date-window bugs before release, or record verified kernel-`st_mtime` / real-`bd` false positives with exact method IDs, `reason`, and task ID in `tools/clock_shift/allowlist.json`.
5. Review any `ALLOWLISTED_BOMB` or `FLAKY` warnings in the summary before tagging.
