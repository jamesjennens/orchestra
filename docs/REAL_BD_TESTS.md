# Native bd test coverage

The [Tests workflow](../.github/workflows/tests.yml) runs
`python -X utf8 tests/run_ci.py` on Ubuntu and Windows with Python 3.10 and 3.13.
All four jobs use portable discovery. The workflow supplies neither `bd` nor
`ORCHESTRA_BD_BIN`, so report the classes below as skipped in CI. The Linux
operator run supplies the tracker and its sibling `dolt` executable.

The inventory combines source inspection with the verbose Linux discovery
output without bd. The following source search finds candidate files, including
fixtures whose skips are inherited by other test classes.

```sh
git grep -il -E '(skipIf|skipUnless|SkipTest).*([Bb][Dd]|ORCHESTRA.*(ROOT|KIT))' -- 'tests/test_*.py'
```

On the 11-26 batch base `4e3e4c79`, this search finds 80 files. The inventory
lists 102 classes across 81 modules. Some classes inherit their skip from a
fixture in another module. For delivery, report the command, the exact unittest
result, and which native cases skipped. The Linux CI replica can also skip
Windows-only and separately opted-in cases.

## Run on koopa

From the checkout being validated, put the operator's pinned `bd` and its
sibling `dolt` on the operator's PATH. The command below runs the named classes
at nice level 10 with an owned scratch home and temporary directory. The test
fixtures create their own data and loopback listeners.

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
classes = re.findall(r"^- `(test_[a-z0-9_]+\.[A-Za-z0-9_]+)`$", doc, re.MULTILINE)
if not classes:
    sys.exit("The native class inventory is empty")
with TemporaryDirectory(prefix="orchestra-native-", dir="/dev/shm") as scratch:
    home, tmp = Path(scratch) / "home", Path(scratch) / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp), ORCHESTRA_BD_BIN=bd,
               PYTHONPATH=os.pathsep.join((str(root), str(root / "tests"))))
    result = subprocess.run(["nice", "-n", "10", sys.executable, "-X", "utf8",
                             "-m", "unittest", "-v", *classes], env=env)
sys.exit(result.returncode)
PYTHON
```

Supply these optional fixtures before running the same command to cover their
cases. List each affected skip if a fixture is unavailable.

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

## Classes skipped by the portable run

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
- `test_field_history_real_bd.RealBdFieldHistoryTests`
- `test_finding_work.RealStackOrderTests`
- `test_followon_admin.FollowonAdminCommandTests`
- `test_followon_real_bd.FollowonEndpointTests`
- `test_followon_real_bd.FollowonWebRouteTests`
- `test_guidance_ack_move_real_bd.GuidanceAckMoveRealBdTests`
- `test_host_reads.RealStackTests`
- `test_http_delivery.RealBdHttpDeliveryTests`
- `test_http_session_limits_real_bd.OfficeSettingRealStackTests`
- `test_http_state_restore_truth.RestoreLeftoverRealBdTests`
- `test_http_state_restore_truth.StateRestoreRealBdTests`
- `test_integrated_move_real_bd.IntegratedMoveRealBdTests`
- `test_interface_duplicates_native.NativeDuplicateInterfaceTests`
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
- `test_rooms_items_real_bd.RoomsItemsRealBdTests`
- `test_task_files_ops_real_bd.TaskFilesOpsRealBdTests`
- `test_task_files_real_bd.TaskFilesRealBdTests`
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
