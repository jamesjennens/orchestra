# Native bd test coverage

The [Tests workflow](../.github/workflows/tests.yml) splits each portable unit job
(`python -X utf8 tests/run_ci.py --shard ...` on Ubuntu in 4 parts and Windows in 5 parts,
with Python 3.10 and 3.13) across `unit-part`, then merges and proves completeness in the
four `unit` jobs (`test-results-<os>-<python>`). All unit parts use portable discovery.
The unit jobs supply neither `bd` nor `ORCHESTRA_BD_BIN`, so report the classes below as
skipped in portable unit runs (while the separate 8-shard `native` job provisions `bd` and
`dolt`). The Linux operator run supplies the tracker and its sibling `dolt` executable.

The inventory on the 12-03 batch base `422065bc` has 108 classes and one
individually guarded method, across 87 modules. Four of those classes and the
method can run in a nominally portable run on goomba because
`tests/test_retired_holder_lanes.py` selects the installed tracker at import
time. The CI workers have no such installation. For delivery, report the
command, the exact unittest result, and which native cases skipped. The Linux
CI replica can also skip Windows-only and separately opted-in cases.

## Rebuild the inventory

From the checkout root on POSIX, discover the same suite as the CI runner
without executing it. Suppress the known tracker probes for the discovery
process, and clear the optional native-membership fixture. Read inherited skip
markers from discovered test cases. Scan method bodies for explicit missing-bd
skips and verify that those methods are also present in discovery. The output
is the sorted target list below, ready to compare with the document.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 - <<'PYTHON'
import ast
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path.cwd()
fallback_bd = {Path("/opt/orchestra-bd/bin/bd"),
               root.parent / ".tmp/runtime/bin/bd"}
original_is_file = Path.is_file
original_which = shutil.which

def without_bd(path):
    return path not in fallback_bd and original_is_file(path)

def which(command, *args, **kwargs):
    return None if command == "bd" else original_which(command, *args, **kwargs)

def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item

def native_skip(reason):
    return ("ORCHESTRA_BD_BIN" in reason or "ORCHESTRA_MEMBERSHIP_TEST_ROOT" in reason
            or reason == "bd is not installed on this host")

sys.path.insert(0, str(root))
loader = unittest.TestLoader()
with patch.dict(os.environ):
    for key in ("ORCHESTRA_BD_BIN", "ORCHESTRA_MEMBERSHIP_TEST_ROOT"):
        os.environ.pop(key, None)
    with patch.object(Path, "is_file", without_bd), patch.object(shutil, "which", which):
        discovered = list(cases(loader.discover(str(root / "tests"))))
if loader.errors:
    sys.exit("\n".join(loader.errors))

classes = set()
methods = set()
for case in discovered:
    cls = type(case)
    class_id, _ = case.id().rsplit(".", 1)
    if getattr(cls, "__unittest_skip__", False) and native_skip(cls.__unittest_skip_why__):
        classes.add(class_id)
    method = getattr(case, case._testMethodName)
    if getattr(method, "__unittest_skip__", False) and native_skip(method.__unittest_skip_why__):
        methods.add(case.id())

# A method can skip inside its body, before unittest sees a skip marker.
for path in sorted((root / "tests").glob("test_*.py")):
    for cls in ast.parse(path.read_bytes()).body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or not method.name.startswith("test"):
                continue
            if any(isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                   and call.func.attr == "skipTest" and call.args
                   and isinstance(call.args[0], ast.Constant)
                   and isinstance(call.args[0].value, str) and native_skip(call.args[0].value)
                   for call in ast.walk(method)):
                methods.add(f"{path.stem}.{cls.name}.{method.name}")
known = {case.id() for case in discovered}
assert methods <= known, sorted(methods - known)
methods = {name for name in methods if name.rsplit(".", 1)[0] not in classes}
targets = sorted(classes | methods)
print("\n".join(f"- `{name}`" for name in targets))
print(f"{len(classes)} classes, {len(methods)} method-level targets, "
      f"{len({name.split('.')[0] for name in targets})} modules", file=sys.stderr)
PYTHON
```

## Run on koopa

From the checkout being validated, put the operator's pinned `bd` and its
sibling `dolt` on the operator's PATH. The command below runs the named classes
and the individually guarded method at nice level 10. The scratch home and
temporary directory live in RAM-backed `/dev/shm` and are removed on exit. The
test fixtures create their own data and loopback listeners.

```sh
python3 - <<'PYTHON'
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

bd = shutil.which("bd")
if not bd or not Path(bd).with_name("dolt").is_file():
    sys.exit("Put the pinned bd and its sibling dolt on PATH")
root = Path.cwd()
doc = (root / "docs" / "REAL_BD_TESTS.md").read_text(encoding="utf-8")
targets = re.findall(r"^- `(test_[a-z0-9_]+\.[A-Za-z0-9_]+(?:\.test_[A-Za-z0-9_]+)?)`$",
                     doc, re.MULTILINE)
if not targets:
    sys.exit("The native test inventory is empty")
with TemporaryDirectory(prefix="orchestra-native-", dir="/dev/shm") as scratch:
    home, tmp = Path(scratch) / "home", Path(scratch) / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp), ORCHESTRA_BD_BIN=bd,
               PYTHONPATH=os.pathsep.join((str(root), str(root / "tests"))))
    result = subprocess.run(["nice", "-n", "10", sys.executable, "-X", "utf8",
                             "-m", "unittest", "-v", *targets], env=env)
sys.exit(result.returncode)
PYTHON
```

Supply these optional fixtures before running the same command to cover their
cases. List each affected skip if a fixture or platform prerequisite is
unavailable.

- `test_checkpoint_real_bd.RealBdCheckpointCompatibilityTests` uses
  `ORCHESTRA_CHECKPOINT_ROLLBACK_KIT` pointing to an owned checkout of
  `cd980cd`.
- `test_native_membership_real_bd.NativeMembershipTests` uses
  `ORCHESTRA_MEMBERSHIP_TEST_ROOT` pointing to an owned disposable, running
  bd runtime whose `.orchestra-test-runtime` marker reads
  `synthetic test runtime`.
- `test_lifecycle_voids_native.NativeVoidTests` uses the repository history
  to export the pre-VOID kit, or an owned checkout specified by
  `ORCHESTRA_F0_REVIEW_BASE` when the history is unavailable.
- `RealEndpointBdStandardsR7Tests.test_real_endpoint_bd_0600_stat_paths_waivers_fault_and_project_get`
  requires a non-root POSIX account for its file permission checks.

## Coordinator batch-runner step: `+30`-day wall-clock shift guard

The kittrial coordinator runs the full wall-clock shift sweep (`--tier full`) as
part of the release batch suite before tagging (see
[CLOCK_SHIFT_GUARD.md](CLOCK_SHIFT_GUARD.md) for the release checklist and
allowlist rules). On a shared host, run it only through the kit's heavy-run gate,
`helper/heavy-run.sh`, which runs it at `nice -n 10`,
with `OMP_NUM_THREADS=1` and isolated scratch `HOME`/`TMPDIR`:

```sh
OMP_NUM_THREADS=1 HEAVY_RUN_DIR=<your slot directory> bash helper/heavy-run.sh \
  python3 -X utf8 tools/clock_shift_run.py \
  --days 30 --tier full --total-budget 9000
```

## Tests skipped without native bd

- `test_accept_pending_native.NativeAcceptPendingTests`
- `test_agent_approval_credentials.RealBdTests`
- `test_agent_approval_integration_560.AgentApprovalIntegration`
- `test_agent_attention_followups.NativeAttentionFollowups`
- `test_agent_attention_followups.NativeAttentionHiddenScale`
- `test_agent_lifetime_real_bd.NativeLifetimeTests`
- `test_agent_md_assign_550.RealRouteTests`
- `test_approval_basis_540_real_bd.ApprovalBasisRealBd`
- `test_approval_basis_writers.RealWriterTests`
- `test_assignee_names_endpoint.AssigneeNameEndpointTests`
- `test_authority_block_followups.NativeBlockRefusalTests`
- `test_bd_env_real_bd.RealBdRoleEnvTests`
- `test_bd_label_aliases.RealBdLabelAliasTests`
- `test_bd_refusals.RealBdTests`
- `test_bd_write_flags.RealBdHelpTests`
- `test_capability_validate_real_bd.CapabilityValidateRealBdTests`
- `test_checkpoint_carry_refusal.RealBdCarryRefusalTests`
- `test_checkpoint_real_bd.RealBdCheckpointCompatibilityTests`
- `test_checkpoint_wait_real_bd.NativeCheckpointWaitTests`
- `test_claim_held.RealStackTests`
- `test_claim_limit.IntegratedNotCountedRealStackTests`
- `test_claim_limit.RealStackClaimLimitTests`
- `test_claim_limit.RealStackClaimReleaseTests`
- `test_claiming_real_bd.ClaimingRealBdTests`
- `test_closed_work_queue.NativeClosedQueueTests`
- `test_comment_attention_real_bd.NativeCommentWaitTests`
- `test_context_pointers_real_bd.NativePointerTests`
- `test_coordinator_acceptance_real_bd.RealBdCoordinatorAcceptanceTests`
- `test_coordinator_grant_real.RealStackTests`
- `test_coordinator_http_wait.NativeCoordinatorWaitTests`
- `test_coordinator_rules_endpoint.CoordinatorRulesEndpointTests`
- `test_coordinator_rules_endpoint.CoordinatorRulesWebRouteTests`
- `test_credential_actor.RealBdTrackerActorTests`
- `test_decision_attest.WebRouteTests`
- `test_delegation_recovery_native.NativeDelegationRecoveryTests`
- `test_delegations_native.NativeDelegationTests`
- `test_description_bound.NativeBoundTests`
- `test_export_line_separators_real_bd.NativeExportLineTests`
- `test_field_history_real_bd.FieldChanges`
- `test_field_history_real_bd.FieldChangesInNewYork`
- `test_field_history_real_bd.TheCostDoesNotGrowWithThePast`
- `test_finding_work.RealStackOrderTests`
- `test_followon_admin.FollowonAdminCommandTests`
- `test_followon_real_bd.FollowonEndpointTests`
- `test_followon_real_bd.FollowonWebRouteTests`
- `test_guidance_ack_move_real_bd.GuidanceAckMoveRealBdTests`
- `test_host_reads.RealStackTests`
- `test_http_delivery.RealBdHttpDeliveryTests`
- `test_http_review_standards.RealEndpointBdStandardsR7Tests.test_real_endpoint_bd_0600_stat_paths_waivers_fault_and_project_get`
- `test_http_session_limits_real_bd.OfficeSettingRealStackTests`
- `test_http_state_restore_truth.RestoreLeftoverRealBdTests`
- `test_http_state_restore_truth.StateRestoreRealBdTests`
- `test_integrated_move_real_bd.IntegratedMoveRealBdTests`
- `test_interface_duplicates_native.NativeDuplicateInterfaceTests`
- `test_interface_verification_native.NativeVerificationTests`
- `test_interfaces_native.NativeHostOperatorInterfaceReviseTests`
- `test_interfaces_native.NativeInterfaceAuthorityTests`
- `test_interfaces_native.NativeInterfaceConcurrencyTests`
- `test_interfaces_native.NativeInterfaceTests`
- `test_interfaces_native.NativeProgramViewInterfacesFlagsTests`
- `test_interfaces_native.NativeProgramViewInterfacesGateTests`
- `test_interfaces_native.NativeProgramViewInterfacesOffPageTests`
- `test_interfaces_native.NativeProgramViewInterfacesUnsettledTests`
- `test_lanes_real_bd.NativeLanesAuthorityTests`
- `test_lanes_real_bd.RealBdLaneStateTests`
- `test_lifecycle_d2_native.NativeAssignmentAuditTests`
- `test_lifecycle_d2_native.NativeAuditTests`
- `test_lifecycle_d2_native.NativeReleaseAuditTests`
- `test_lifecycle_scope_real_bd.LiveScopeRealBdTests`
- `test_lifecycle_voids_native.NativeVoidTests`
- `test_merge_slot_real_bd.MergeSlotRealBdTests`
- `test_native_membership_real_bd.NativeMembershipTests`
- `test_open_items_gaps.ModeGuardRealBdTests`
- `test_program_decisions.NativeDecisionTests`
- `test_program_lanes.RealBdEndpointBackendTests`
- `test_program_links.NativeLinkTests`
- `test_program_view.NativeProgramTests`
- `test_qualified_pointers.NativeTraceTests`
- `test_raw_lifecycle_native.NativeLifecycleTests`
- `test_raw_lifecycle_native.NativeUpdateLabelSpellings`
- `test_read_cache_real_bd.ReadCacheRealBdTests`
- `test_release_fresh_read.FreshReadReleaseTests`
- `test_requirement_baseline_real_bd.NativeBaselineTests`
- `test_requirement_owner_real_bd.NativeCoordinatorTests`
- `test_requirement_owner_real_bd.NativeOwnerTests`
- `test_requirement_owner_real_bd.NativeTerminalTests`
- `test_requirement_terminal_timeout_native.TerminalTimeoutNativeTests`
- `test_retired_holder_lanes.RealBdRetiredHolderLanesTests`
- `test_review_rounds_real_bd.ReviewRoundRealBdTests`
- `test_rooms_items_real_bd.RoomsItemsRealBdTests`
- `test_task_files_ops_real_bd.TaskFilesOpsRealBdTests`
- `test_task_files_real_bd.TaskFilesRealBdTests`
- `test_task_files_ssh.TaskFilesOverSshTests`
- `test_task_writes_ebjl.HostTodayTests`
- `test_waits_real_bd.RealBdWaitingTests`
- `test_web_coordinator_gaps.NativeWebCoordinatorGapsTests`
- `test_web_guidance_http.NativeGuidanceHttpTests`
- `test_web_lifecycle_backup_native.NativeMarkBackupTests`
- `test_web_lifecycle_client_native.NativeLifecycleClientTests`
- `test_web_lifecycle_cuts_native.NativeMarkCutTests`
- `test_web_lifecycle_holds_native.NativeHoldWebTests`
- `test_web_lifecycle_native.NativeLifecycleTests`
- `test_web_lifecycle_strict_native.NativeStrictFactTests`
- `test_web_merge_slot.NativeWebSlotTests`
- `test_web_merge_slot_held.WebMergeSlotHeldTests`
- `test_web_records.NativeCapabilityRetirementTests`
- `test_web_records.NativeDelegationTests`
- `test_web_records.NativeIndependentApprovalTests`
- `test_web_records.NativeWebRecordsTests`
- `test_web_release_native.NativeReleaseWebTests`
- `test_web_task_assignment.NativeAssignmentTests`
- `test_work_summary_native.NativeSummaryTests`
