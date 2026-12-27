# HTTP mutation persistence

The following inventory counts call sites, including wrapper forwarding paths; one handler can cover several operations. It is a source inventory, not a promise of a transaction across JSON, SQLite and the canonical backend.

## Project registration and confirmation

The registration callback passes its `registered_by` mark into `create_project`, so one save writes the project record and its mark together and a kill or a failed save cannot leave a project on disk without the mark; a failed create save also takes the record and its membership back out of memory, so no later save can make an unaudited registration durable. The confirmation callback saves `confirmed_by`, `confirmed_at` and any backfilled `registered_by` before its success receipt, and puts them back — the earlier values, present or absent, exactly — if that save raises, so a failed save leaves no unaudited confirmation in memory for the next save of anything to make durable. A process killed after a committed receipt therefore replays only a durable complete effect. A kill before the effect save cannot replay success; a kill after the effect save but before the receipt leaves an in-progress identity that refuses the identical key for `idempotency_ttl` (24 hours; it is the module constant `IDEMPOTENCY_TTL_SECONDS`, not a setting). The caller (a superuser on both routes) gets out with a new key (or none), which is answered from the true state: a registration of a record already written answers 409 "already registered", and a confirmation of a record already confirmed answers 409 "This project needs no confirmation"; an exact retry of a committed request replays its own answer. The path that once raised after the state file had been renamed into place (the "saved again" print in `Store._write`) is closed (review of kittrial-5bb.487 F2): nothing after the replace can make a save raise, so a save that raises left nothing of its effect on disk and the undo of memory matches the file. Ordinary route retry behavior is otherwise unchanged. The final route audit save follows the receipt, so a crash can still omit that audit entry; these fixes do not claim cross-store atomic audit persistence.

## A failed save of an authority change (kittrial-5bb.487)

`Store.save` raises only before its atomic replace (the state lock not had within its wait, or the temporary not written or renamed), so when it raises nothing of that save is on disk. What follows the replace (the "saved again" line on stderr, releasing the lock) cannot make it raise: a broken log stream does not turn a written state into a failed save whose widening would be undone in memory and return from the file at the next restart (review of kittrial-5bb.487 F2). What the mutation did in memory is then judged by its direction:

- **A widening is taken back.** `create_user`, `set_project_grant`, `issue_credential`, `grant_coordinator`, `grant_release`, `set_agent_approval` to `by-agent`, `set_member` adding or promoting a member, `create_agent`, `enable_agent`, `update_agent` adding a project, re-enabling or raising the claim limit, `issue_reset`, `_login` (the session), and the new secret of `change_password` and `redeem_reset` (whose reset value stays usable) are restored exactly to what they were, and the audit events the mutation appended are removed (`http_auth._Widening`), also when the audit is at its cap: the trim of the oldest events waits until the mutation is over. If the save's lock wait ran out, the unsaved mark it set is taken back with the change, since memory again equals the file. The route answers as before (500, or "cannot say" for a lock wait); both are true, nothing was done, and the same request may be sent again. Before this, a grant whose save failed stayed in memory, was in force at once with no audit entry, and became durable with the next unrelated save (Fable audit kittrial-5bb.482 F1).
- **A narrowing keeps its effect.** A revoke, a demotion, a removal, a disable, an archive, a logout, the strict agent-approval rule, and the revocations that a password change or reset makes stay in force in memory (`Service._save_narrowing`), as credential revocation already did. The state is marked unsaved, and the route appends an audit event with outcome `committed-unsaved` (an agent credential revocation's own event takes that outcome instead of `committed`); the next save that succeeds writes both. If the service stops before such a save, the narrowing and its event are lost with the rest of the unsaved state: the owner, who was told the outcome could not be confirmed, must do it again. A retry of a kept narrowing is a new request, not a replay: its reservation was released, so it answers from the state (a revoke already held answers 404).
- **One exception:** `register_host_created` is not taken back. The host has already created the project, so its web record is a fact, not a grant; it is kept the way a narrowing is (marked unsaved, audited `committed-unsaved`) and the creator's same request registers it (kittrial-5bb.156).
- The undo puts back each value the mutation remembered before writing it (for coordinator and release grants and the approval rule that is the project's whole family, deep-copied), under `store.lock`; a narrowing another request kept unsaved earlier is part of that value and survives it.

**Checking a live installation (read-only).** A grant written by the earlier behaviour has no `committed` audit event of its own. `tools/authority_audit_check.py STATE_FILE` checks each entry of `coordinator_grants` and `release_grants` (`granted_by`, `granted_at`), each project's `agent_approval` (`set_by`, `set_at`) and each credential (`created_at`) against the state's `audit`: an event of its route within `--slack` seconds that names the same entry (the agent or credential id when the event carries one, else the account), outcome `committed` or `committed-unsaved`. The account check accepts a superuser's event, since a superuser may act for another account. The audit keeps the newest `AUDIT_LIMIT` events, so an entry older than the oldest kept event is reported as unchecked, not as a phantom. It does not check memberships, project grants, agent project lists or `enabled`, which carry no time of their own. It refuses a state file whose `schema_version` it does not know, and changes nothing.

## The coordinator grant

`grant_coordinator` and `revoke_coordinator` save the state inside the service method, before the route writes its audit entry and its receipt. If the process dies between that save and the receipt, the grant (or its removal) is on disk with **no audit entry**, and the same idempotency key answers `409` "in progress" until its reservation expires. Every route of this inventory whose contract reads "Service method has an inner save" has that window; it is not changed here. A grant that ends because its agent left the project (`agents_update`, `project_agent_revoke`) is deleted and audited in the same save as the change that ended it.

## Call-site inventory

### Web merge-slot writes

| Handler | Operation | Effect and receipt locations |
| --- | --- | --- |
| `merge_slot_acquire` | `merge-slot.acquire` | Native project slot plus `.merge-context.json`; existing project guarded operation journal, service canonical result and HTTP receipt. |
| `merge_slot_release` | `merge-slot.release` | Native project slot; saved context retained; existing project guarded operation journal, service canonical result and HTTP receipt. |
| `merge_slot_force_release` | `merge-slot.force-release` | Native holder comparison and release under the project lock; existing guarded journal, service canonical result and HTTP receipt. |
| `merge_slot_create` | `merge-slot.create` | Native slot creation/shape repair, preserving a recorded holder; existing guarded journal, service canonical result and HTTP receipt. |

Like every canonical write that has a key, each confirmed operation saves one committed web audit entry in the existing service JSON document before its HTTP receipt, with project, task (null when no context exists), authenticated actor, operation id, and holder before/after; force release also records its bounded reason. An exact retry deduplicates that entry by project/action/operation id and uses the original canonical result. An entry that cannot be saved is taken back, with the wake receipts of the same save, and the key stays `unknown`; a key that cannot be finished leaves the entry and stays `unknown`. Both answer 503, and the exact retry finishes what is missing. A refusal with 4xx before any native write releases the reservation and is recorded as `rejected` (401 and 403 as `denied`); after any other failure, also one before any native write, the key stays `unknown` and still belongs to its request; an interrupted native write keeps the guarded identity uncertain and requires inspection/reconciliation. No transaction across native data, the guarded journal, service JSON and receipt SQLite is claimed. The native result may precede its web audit after a crash; the stable identity permits a confirmed canonical replay to finish the audit without repeating the effect. No new store or backup family is added.

| Handler | Operation | Persistence contract |
| --- | --- | --- |
| `accounts_create` | `accounts.create` | Service method has an inner save; conditional paths need route-specific proof. |
| `account_password` | `accounts.password` | Service method has an inner save; conditional paths need route-specific proof. |
| `account_reset` | `accounts.reset` | Service method has an inner save; conditional paths need route-specific proof. |
| `account_disable` | `accounts.disable` | Service method has an inner save; conditional paths need route-specific proof. |
| `projects_create` | `projects.create` | Service method has an inner save; conditional paths need route-specific proof. |
| `_project_host_create` | `projects.host-create` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `_project_register` | `projects.create` | Complete JSON effect saved in callback before receipt; subprocess crash/restart covered. |
| `_refuse_unless_replay` | `projects.create`, `projects.confirm` or `projects.host-create` (the route the caller named) | Refusal or receipt replay; no new effect. |
| `project_confirm` | `projects.confirm` | Complete JSON effect saved in callback before receipt; subprocess crash/restart covered. |
| `project_update` | `projects.update` | Service method has an inner save; conditional paths need route-specific proof. |
| `_onboarding_write` | `projects.onboarding` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `project_archive` | `projects.archive` | Service method has an inner save; conditional paths need route-specific proof. |
| `member_set` | `members.set` | Service method has an inner save; conditional paths need route-specific proof. |
| `member_remove` | `members.remove` | Service method has an inner save; conditional paths need route-specific proof. |
| `credential_issue` | `credentials.issue` | Service method has an inner save; conditional paths need route-specific proof. |
| `credential_revoke` | `credentials.revoke` | Service method has an inner save; conditional paths need route-specific proof. |
| `agents_create` | `agents.create` | Service method has an inner save; conditional paths need route-specific proof. |
| `agents_update` | `agents.update` | Service method has an inner save; conditional paths need route-specific proof. |
| `agents_disable` | `agents.disable` | Service method has an inner save; conditional paths need route-specific proof. |
| `agents_enable` | `agents.enable` | Service method has an inner save; conditional paths need route-specific proof. |
| `agents_credential_issue` | `agents.credentials.issue` | Credential transaction: JSON save before receipt; absent-agent path refuses. |
| `agents_credential_revoke` | `agents.credentials.revoke` | Credential transaction: JSON save before receipt; absent-agent path refuses. |
| `_mutate_agent_credential` | `agents.credentials.issue` | Credential transaction: JSON save before receipt; absent-agent path refuses. |
| `_mutate_agent_credential` | `agents.credentials.revoke` | Credential transaction: JSON save before receipt; absent-agent path refuses. |
| `project_agent_revoke` | `agents.project.revoke` | Service method has an inner save; conditional paths need route-specific proof. |
| `project_agent_coordinator_grant` | `agents.coordinator.grant` | Service method has an inner save (`grant_coordinator`); a grant that is already there writes nothing. See "The coordinator grant" below. |
| `project_agent_coordinator_revoke` | `agents.coordinator.revoke` | Service method has an inner save (`revoke_coordinator`). See "The coordinator grant" below. |
| `tasks_create` | `tasks.create` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `tasks_update` | `tasks.update` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `_requirements_write` | the `requirements.*` operations (create, revise, accept, withdraw, supersede, finish, abandon, release, governance) | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `proposals_submit` | `proposals.submit` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `proposals_dispose` | `proposals.dispose` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `tasks_claim` | `tasks.claim` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `checkpoints_add` | `checkpoints.add` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `reviews_add` | `reviews.add` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |
| `feedback_add` | `feedback.add` | Canonical backend operation/journal; local receipt alone does not prove external atomicity. |

There are 32 direct `_mutate` call sites and two credential-wrapper call sites. Backend operations require their own journal and recovery evidence; an inner-save witness does not prove every conditional path.

## The merge-acquire journal probe (kittrial-5bb.750)

A keyed `merge-acquire` (web, or host with an `operation_id`) answers a reused operation id **before** the merge gate: `http_authority.journal_request_conflict` reads this id's row through `OperationJournal.peek`, which only reads. The probe takes no lock, writes nothing in the project, and never opens a source journal file with SQLite. It reads a private copy between two samples, S0 and S1. A journal it cannot read reliably refuses the acquire with the journal-unknown sentence (`unreadable-store`, `unreadable-legacy`, `malformed-legacy`, `malformed-record`, `changed-during-read`, `rollback-journal`, `sidecar-without-store`, `wal-without-shm`) before the gate. It reads a store only on Linux x86_64. Everywhere else, including Linux aarch64, a store answers `unreadable-store`; a legacy-only journal, or no journal at all, is still read.

**What it detects.** It detects a difference in what its samples read, and nothing more. Those are:

- the `lstat` of the six journal names;
- the bytes of the store and the `-wal`, which it hashes;
- the `-shm` WAL-index header;
- the bytes of the legacy document;
- the two lock queries.

A commit that changes none of these between S0's first content read and S1's final content check is not seen. In particular, a store that had no sidecars at S0 can take a commit before the final main-file hash and leave that hash unchanged (reproduced on SQLite 3.37.2). A commit like that is **late**, as are a transaction still in flight at S1 and any commit after S1. With no store, a migration that creates the store after S1's names is answered from the captured legacy document. That holds only when the document validated; one that did not is refused (`unreadable-legacy` or `malformed-legacy`). No lock is added, and there is no third sample.

**What a late commit can do (W3).** When the probe answers "no conflict", base's `run_guarded` runs exactly as before. It builds the journal and looks the id up. It refuses a different principal, a different request, an expired identity or a reserved one, and only then reserves. The gate reads no operation journal. So a late commit can cost **precedence**: the answer is the gate's refusal, or base's own post-gate refusal, instead of the probe's conflict. It can never turn the request into a merge that base would refuse. A commit inside base's own `lookup`→`reserve` interval gets base's outcome, as it did before. That gap, and the writers below, are a separate follow-up.

**The writers that share no lock with an acquire.** A web acquire holds the project lock and the service's authority lock. A host acquire holds the project lock only, because an SSH launch has no authority store. A writer can change this id's row in four ways:

- **K1:** another request reserves the id; `_admit` replaces the row.
- **K2:** the request that owns the row finishes it. It can do that in three ways:
  - `complete`, which replaces the row with its committed receipt (same principal and hash);
  - `mark_unknown`, which keeps the row and changes only its state;
  - `discard`, which deletes the row and leaves the id **absent**.
- **K3:** any `reserve` or `complete`, for any id, deletes tombstones past the 30-day horizon.
- **K4:** a migration imports the id's record from the legacy document.

Principals come in two families:

- **Host principals** are keyed by actor, `actor:<label>`, and the same actor always gives the same principal.
- **Web principals** are `user:…|cred:…|session:…` and never equal an `actor:` key.

The probe answers only for the same principal or, on the web, for another session of the same account.

| Writer path | Shares a lock with a web acquire? | With a host acquire? | Changes to this id | Outcome for this request when the commit is late |
|---|---|---|---|---|
| **Host per-item batch:** `capability-verify`, and `reference-apply` or `capability-apply` with `items`. The project hold is per item, inside the effect. | no | no | **K1** with an actor-keyed host principal. With the same actor, the hash differs because the action does; another actor gives a different principal. **K2** on its own row. **K3**. | If the gate refuses, the gate's refusal. Otherwise base's post-gate refusal: "reused with a different request" for the same actor, or "belongs to a different principal" for another actor. K2 `complete` or `mark_unknown` keeps the principal and hash, so the answer is unchanged. K2 `discard` leaves the id absent, so base reserves afresh. Inside base's `lookup`→`reserve` interval: base's own outcome. Never `UNKNOWN`. |
| **Web per-item batch:** the same code with the authority store. | yes (authority lock) | no | **K1** with a web principal, never the host's `actor:` key. **K2**, **K3**. | Against a web acquire: none, because the two are serialized. Against a host acquire: as the row above, with "belongs to a different principal" for K1. |
| **Web-release deploy:** only its query arm takes the project lock; the deploy holds the authority lock alone. | yes (authority lock) | no | **K1** (web principal, a release action), **K2**, **K3**. | Against a host acquire: the gate's refusal, base's "belongs to a different principal", or base's own outcome inside its interval. |
| **Horizon-expired tombstone deletion** inside `_admit`, run by every row above and by every `reserve` or `complete` anywhere. | as its caller | as its caller | **K3**: the id's tombstone becomes absent. This happens only past 30 days, never while the store is suspect. Base's retry contract covers exact retries up to 29 days. | Seen at t as another request: the probe's conflict, with zero gate calls. Seen at t as the same request: the probe passes, and base answers "expired", or reserves afresh if the deletion lands first. Compacting a row to a tombstone keeps its principal and hash, so it never changes the probe's answer. |
| **Different principal.** Base refuses a different principal before it compares the hash. | — | — | **K1** by another principal. | Visible at t, on the host and for another web account: no probe refusal. The answer is the gate's refusal, or base's "belongs to a different principal" after the gate. **The exception:** on the web, another session of the **same account** is answered by the probe before the gate. A changed request gets "reused with a different request"; an identical one gets the other-session sentence (409, zero gate calls). Late: the same answers, or base's own outcome inside its interval. |
| **Migration** from any `lookup`, `reserve` or snapshot. The HTTP point lookup runs outside both locks. The owner-requirements and baseline reads run under the endpoint adapter's project lock. | no for the HTTP lookup; yes (project lock) for the others | the same | **K4** only. It imports rows already in the legacy document, with the marker, in one transaction. | Nothing new, when the captured document validated: the window read that document or saw the marker. |
| **Operator maintenance:** `admin.py journal`, and every host guarded write under the project hold. | yes (project lock) | yes (project lock) | **K2**, **K3**, prune and reset. | None: serialized with both acquires. |

Any other guarded write that holds neither lock falls into one of these rows by the kind of change it makes, K1 to K4. Its outcome follows from the kind, not from the route.

## Regression evidence

`tests/test_project_receipt_durability.py` uses actual loopback HTTP, SQLite receipts, subprocess termination and a fresh service restart. Its canonical existence check uses the synthetic endpoint stub, not a live database. It covers both project effects before their JSON save, before receipt commit and after receipt commit, as well as failed confirmation persistence and conflicting retries. No private review evidence is required to run these probes.
