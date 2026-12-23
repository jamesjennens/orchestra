# Resume, contribution revisions and actionable reviews

These commands use `b` for your configured client prefix, including project and actor. Read `docs sessions` and `docs worker-guide` too. These records add workflow state; they do not set any of the six lifecycle facts.

## Returning worker: resume before choosing unrelated work

Keep the actor returned by your original registration. Reuse it on a later run of the same worker:

```sh
ssh HOST python3 /PATH/kit/worker.py --root /PATH/runtime --project PROJECT --actor SAVED_ACTOR resume
```

This records a durable resume event without allocating another actor or changing task ownership, then prints onboarding and your work queue with revision requests first. The emitted request ID can be reused after an uncertain response. With a local client, `b session resume` records the event and `b work --mine` retrieves the queue.

Do not call `start` again merely because the harness started a fresh process. Retain the actor in private worker configuration or handoff notes. Registered resume requires a registered actor. Existing legacy actors can still use `onboard` and `work --mine` under their original actor; do not invent a registration to replace them implicitly. Matching names and elapsed time never authorize takeover.

## Replacement worker: explicit handoff

For a new actor taking over an existing task, the current owner supplies this JSON (use an exact saved target actor, not a display name):

```json
{
  "schema_version": 1,
  "operation_id": "handoff-001",
  "task": "example-task",
  "from_actor": "OLD_ACTOR",
  "to_actor": "NEW_ACTOR",
  "reason": "Continue the recorded contribution in response to review.",
  "approval": "Pointer to the agreed handoff or owner authorization."
}
```

The **old owner** runs `b handoff example-task --file handoff.json`. The new worker cannot invoke this operation under its own actor to acquire someone else's work.

If the old worker has ended and cannot perform the handoff, an operator acting on explicit coordinator/project-owner authorization runs:

```sh
python3 admin.py --root /PATH/runtime handoff PROJECT --actor COORDINATOR_ACTOR --file handoff.json
```

This operator-only path records the initiator, approval evidence, old/new actor and reason. It is not a new permission system: service-account shell access remains trusted, and approval evidence must reflect actual authorization. The contributor endpoint does not accept an operator override.

Handoff checks the expected current owner, journals the operation, records native intent/completion comments and changes only the assignee. It does not reopen/close tasks, change review/lifecycle facts or transfer a merge slot. If interrupted, inspect and retry the exact payload under the same initiating actor/authority. A completed retry never reassigns a task that has subsequently moved again. Pending journals are included in backups and must be reconciled after restore. Reopen a closed task explicitly under existing authority before requesting revisions.

When a handoff request exists, its task, original owner and destination are stored in the request journal. A completed direct transfer settles only the matching pending request. If the native owner update succeeded but its response was lost, an authorized retry reconciles the durable receipt before applying the current-owner check; conflicting request or receipt identities fail closed. Queue reads validate the full request journal before state or owner filtering so malformed records remain visible, including empty filtered pages.

### Claim, handoff and the coordinator's take-over

**The one who has a task changes in three ways, and they are not the same.**

- A **claim** takes a task that is free and open. It never takes a task from somebody:
  bd's own claim refuses a held task ("issue already claimed by NAME") and one that is
  not open, on the host route (`update TASK --claim`) and over the web alike.
- A **handoff** moves a task from its owner to another worker and leaves a trail: the
  owner (or the receiver's request the owner accepts) runs `handoff TASK --file`, or an
  operator with the owner's or coordinator's authorization runs `admin.py handoff`; the
  operation is journalled and the task carries the intent and completion records.
- A **take-over by the coordinator** is the plain update on the host route,
  `update TASK --assignee ACTOR --status in_progress`. It only changes the row: no
  record of who gave what to whom, no check that the old holder agreed, nothing in the
  review chain. It is what a coordinator uses when a task must move and its holder is
  gone or the task was never properly held; it is not refused, and there is no web
  route for it. Prefer the handoff whenever the old holder or an operator can make one,
  and say in a comment on the task why the row was changed when it was not.

**A task that is in progress and has nobody.** A host update can leave a task
`in_progress` with no assignee. It cannot be claimed, by anybody, on either route: bd
answers "issue not claimable: status in_progress" (over the web: 409 "Task is not open
(it is in progress)"). The coordinator settles it on the host route: gives it to
somebody (`update TASK --assignee ACTOR`), or sets it open again (`update TASK --status
open`), after which the first claim takes it. (Measured on bd 1.2.2.)

## Structured contribution delivery

To record a delivered Git bundle, run the following command with the client's usual project, actor and configuration options.

```text
client.py review carry TASK --bundle ABSOLUTE_PATH --base BASE_COMMIT --summary TEXT
          [--lane LANE] [--head COMMIT] [--repository URL] [--supersede-approved]
```

Supply the repository for the first contribution. Later revisions inherit it unless you specify another. Carry hashes a private copy and lists its advertised branch heads and HEAD. If they name multiple commits, select one with `--head`. Both commit arguments take full 40- or 64-character hexadecimal IDs. Carry checks the byte count locally and records the supplied path and SHA-256. It records the path exactly as given, so pass `--bundle` as an absolute path on the host where the reviewer will fetch it. It checks the bundle header. Fetch the commit to check the pack and its prerequisites.

The caller contributes under their own actor. Add `--lane` to carry for a listed external builder under the usual server rules. Carry follows an integrated contribution and supersedes an ordinary revision. When it follows, `--base` must be the prior integration commit, or an integration commit the project recorded after it (see the additive follow-on below). Resetting a standing approval requires `--supersede-approved`. If the review changes after the read, inspect `review TASK` again and decide the relation afresh. Carry retries an uncertain write once with the original operation ID and payload. A successful receipt prints the contribution comment ID and the selected head on standard output, and each of the receipt's warnings, such as review items still open, as a `warning:` line on standard error. SIGTERM or SIGHUP while carry copies and lists the bundle removes the private copy and stops git, and carry exits with status 128 plus the signal number.

Read `b review example-task`. It returns `latest_comment_id`, the current contribution and unresolved review requests. Copy `latest_comment_id` into `previous` for every new operation; use null only for the first operation. Each new assertion has a new operation ID; uncertain retries retain the exact original payload/actor.

The assigned owner submits `b review example-task --file contribution.json`:

```json
{
  "schema_version": 1,
  "operation": "contribute",
  "operation_id": "contribution-001",
  "task": "example-task",
  "previous": null,
  "supersedes": null,
  "follows": null,
  "repository": "https://example.org/team/repository.git",
  "commit": "1111111111111111111111111111111111111111",
  "base_commit": "2222222222222222222222222222222222222222",
  "delivery": {
    "kind": "bundle",
    "path": "HOST:/absolute/review/contribution-v1.bundle",
    "sha256": "3333333333333333333333333333333333333333333333333333333333333333"
  },
  "summary": "Delivered change and verification pointers."
}
```

For remote branches, use `delivery: {"kind":"remote","remote":"git@example.org:team/repository.git","branch":"worker/task"}`. Replace synthetic hashes with exact full commit/base IDs and the actual bundle SHA-256. Remote access and the Git contents of either delivery form are not verified automatically: the reviewer must retrieve, verify and test them. A path bundle's bytes are not read at contribution time; the task-file attachment checks below cover only the stored size and digest. The protocol rejects incomplete delivery fields, not false assertions.

A bundle already attached to **this task** can instead use `delivery: {"kind":"bundle","attachment":"contribution-v1.bundle","sha256":"3333333333333333333333333333333333333333333333333333333333333333","bytes":12345}`. `attachment` is the plain task-file name, never a host path; `bytes` is its optional non-negative byte count. Give exactly one of `path` and `attachment`, and use `bytes` only with `attachment`. Before writing a new contribution, the server requires one unique live, non-withdrawn, non-purged task file matching the name, digest and declared byte count, then reads the stored blob in bounded chunks to verify its actual size and SHA-256. A missing task-file journal, ambiguous or inactive file, size mismatch or digest mismatch is refused before any native write. History validation checks the record's shape only, so later withdrawal or purging does not make an accepted contribution unreadable; an exact retry still reconciles. Retrieve the bytes through the existing task-file download route.

Validation errors name every missing required and unknown review field in sorted order. Bundle-specific refusals name unknown nested fields (including `branch`), an absent or ambiguous source, misplaced `bytes`, an invalid attachment name and an invalid byte count. The existing `{kind,path,sha256}` path form, required top-level `repository`, and remote delivery behavior are unchanged. When a contribution carries a `delivery` object, the disposable in-process HTTP backend applies the same canonical validation as the endpoint backend. The `review_workflow_writes` attachment gate is enforced by the endpoint backend; the in-process backend does not read that installation switch.

Evidence is part of the delivery, not decoration. The `summary` and any linked evidence notes must state the platform the suite ran on and the exact commit tested, give the real pass/fail/skip counts, and enumerate every skipped test with the reason it skipped. A platform-specific behaviour whose test was skipped is unverified: `N passed, 1 skipped` is not evidence that the skipped behaviour works, so the contribution must say so rather than implying a full pass. If the suite could not be run on the deployment/target platform, state that explicitly and state why.

**Evidence checklist for a reviewable contribution:**

- Which platform (name and version/architecture) and which exact commit the suite ran on; if it was not the deployment/target platform, why not.
- The real pass/fail/skip counts from that run, not a summarized "all tests passed".
- Every skipped test, with the reason it was skipped (platform-specific, missing optional dependency, unavailable service, and so on).
- Whether any claimed behaviour rests on a skipped test; if it does, the claim is unverified until the test runs on the platform that exercises it.
- The exact commands and environment a reviewer needs to reproduce the run on the target platform.

For a revision that replaces a rejected or unintegrated contribution, set `previous` to the latest workflow comment and `supersedes` to the current contribution's `comment_id`.

For an **additive follow-on** to work that is already integrated, set `previous` to the latest workflow comment and `follows` to the current contribution's `comment_id`, with `supersedes: null` and `base_commit` set to the prior integration commit, or to an integration commit the project recorded after it (below). Before any native write, the protocol reads the **shared review-state projection** (the same projection `review TASK`, `brief` and `work` use; see below) and requires three independent things of the prior revision:

1. it must be **approved with no unresolved requests** — the raw append-only chain must project `awaiting-integration`;
2. the approving record's **normalised native author** must differ from **both** the prior contribution's author and the **assignee recorded when the approval was written** (`assignee_at_approval`, stamped server-side; a record with no usable snapshot — absent, or an explicit null written while the task was unassigned — falls back to the current assignee), so the contributor's own approval — or the assignee's, before or after a handoff — cannot open the gate; and
3. `integration.fact` must be `passed` with an `integration_commit` for the prior contribution's FULL commit, matched in **any** recorded lifecycle scope rather than only the task's current `lifecycle` scope.

`base_commit` must be that `integration_commit`, **or an integration commit this project recorded after it** (kittrial-5bb.148). Main usually moves before a follow-on is ready, so the later commit is the honest base. The endpoint decides this from the tracker alone:

* **recorded**: the `integration_commit` of a scope whose `integrated` fact is `passed`, on any task of the project, **recorded by a listed operator of the installation** (kittrial-5bb.155; see the limits below), read through the same trusted lifecycle reading as every other reader (a task whose labels and events disagree contributes nothing; a `source_commit` is not an integration commit);
* **after**: the event that recorded that fact was created later than the event that recorded the prior revision's integration. Both times are the tracker's own stamps, compared as times (a fraction of any length and an offset are read; a stamp with no zone is UTC). The tracker stamps whole seconds, and two events in the same second cannot be ordered (the export lists rows by id, not by time), so the same second is not "after": a later base recorded in the very second of the prior integration is refused, and an earlier one is never accepted. A time that is missing or cannot be read is not "after" either;
* **not reverted**: no operator revert record that the host journal confirms names that commit, on any task.

Anything else is refused with zero native writes, in one sentence that names the acceptable bases: `Contribution base_commit must be the prior integration commit <commit>, or an integration commit this project recorded after it (a passed integrated fact on any task, recorded by a listed operator, not reverted); the newest such commit is <commit>. <base> is not accepted: <why>` (or `; none is recorded yet`). The four reasons are that the project has no passed integrated fact naming it; that it was recorded before the prior integration or in the same second; that an operator revert names it; and that it was recorded, later, by somebody who is not a listed operator: `it was recorded as an integration commit by "NAME", who is not a listed operator of this installation. Integrations must be recorded by a listed operator for a later base to count: an operator adds the recorder (admin.py operators add) or records the integration`. A contributor cannot declare a base to be a descendant: there is no field for it.

**Who may record an integration that counts, and the two limits of that (kittrial-5bb.155).** Any actor can record an `integrated` fact on a task, including a task it made for the purpose. So that a contributor cannot make a commit of her choosing an acceptable base, a later base counts only when its fact was recorded under the name of a listed operator (`admin.py operators`). This is the interim rule until kittrial-5bb.106 settles who may write lifecycle facts, and it has two limits, stated plainly:

1. **The exact prior commit is only as strong as who may record an integrated fact.** A follow-on based on exactly the prior revision's integration commit is accepted whoever recorded that integration, as it has been since `follows` exists. A contributor whose contribution was approved by somebody else can record `integrated=passed` for it herself, at a commit of her choosing, and base the follow-on there. The approval by a different person cannot be forged this way; the reviewer of the follow-on still checks its base.
2. **Over SSH an actor name is a declared label.** "Recorded by a listed operator" means "recorded under an operator's name": a caller who reaches the endpoint and names itself as an operator passes. Over HTTP the actor is the authenticated account or agent, which a contributor cannot choose.

What a coordinator needs to know about the operator list here (kittrial-5bb.158):

* **The list is read when the follow-on is checked, not when the integration was recorded.** Listing a recorder makes everything already recorded under that name count as a later base from that moment; removing one makes all of it stop counting. Nothing is stamped on the fact itself.
* **Names match exactly: the whole name, with case.** `Ops` is not `ops`; `ops-2` is not `ops`; an entry that is the beginning of a name (a truncated entry) matches nobody. A recorder that is refused is named in the sentence as it was recorded, so the entry to add can be copied from it.
* **Being on the operator list grants the other operator powers too**: writing void and revert records, and whatever else `admin.py` checks the list for. Listing the coordinator so that its integrations count is a decision about those as well; the other way is to have a listed operator record the integrations.
* **With no list configured, no later base counts.** A follow-on based on exactly the prior integration commit is still accepted.
* **When a commit was recorded more than once**, a revert wins, then a listed operator's later recording, then an unlisted later one, then an earlier one. So a commit recorded before the prior integration and again later by somebody not listed is refused with the reason that names that recorder: the one that can be acted on.

**Over HTTP the refusal arrives whole** (kittrial-5bb.158). The web service hands a canonical refusal on up to 200 characters; cut there, this sentence lost its reason, the recorder's name and what an operator does. For this sentence, and only when the line is nothing but the kit's own words around hexadecimal commit ids and a recorder name of the plain shape (`review_workflow.BASE_REFUSAL`), the limit is 1500, and the sentence is the `message` of the 422 as well as its `detail`. A recorder's name is constrained twice: the lifecycle action accepts only letters, digits and `_.@/-` for an actor, and the sentence repeats a name only if it is such a name of at most 80 characters (otherwise it says "an actor"). A scope may name any string as its integration commit; a refusal that would repeat such a string is not this sentence and is cut at 200 as before.

**If `deployment.private.json` cannot be read**, the review action fails like every other action. Over SSH the endpoint's line names the file, as its busy line names the lock file it waited for; the caller there is somebody who was given the endpoint. Over the web service see docs/HTTP_DEPLOYMENT.md.

What an installation should do meanwhile: put its coordinator on the operator list (`admin.py operators add NAME --actor OPERATOR --reason "why the coordinator is listed"`) and have the coordinator record the integrations. Where integrations were recorded by somebody who is not listed, follow-ons based on exactly the prior integration commit keep working, and a later base is refused with the sentence above until an operator lists the recorder or records the integration.

**What this rule cannot know.** The endpoint has no Git repository. It cannot tell that a recorded integration commit really descends from the prior one, only that the project recorded it, later, as an integration. Two release lines in one project, or a fact recorded with a wrong commit, would pass. A commit of main that no lifecycle fact names (a fix-up made directly on main) is never accepted: base the follow-on on the nearest recorded integration commit. The reviewer verifies the base, as for any contribution.

Native comment authors are **attribution, not authentication**, on the SSH/endpoint path: a client can label itself freely, so rule 2 is a provenance check that refuses the obvious self-approval, not an identity system — an arbitrary third-party label still counts as a distinct author there. Attribution keys are compared case-folded with any `/`-namespace suffix dropped, so `Worker` and `worker/sub` fold to `worker`, and `team/alice` and `team/bob` both fold to `team` (an extra refusal); `worker@host`, `worker-2` and `worker.` stay distinct. The same normalisation applies on the HTTP path. The real approval authority is the HTTP `CAP_APPROVE` capability: on that path the native author is bound to the authenticated principal, and a worker credential can never approve at all. An awaiting-review, changes-requested or approved-but-unintegrated prior is refused with zero native writes, and so is a self-recorded `integrated=passed` lifecycle fact on its own: the lifecycle action only requires `payload.actor == request actor`, so the task owner can write that fact alone. The per-installation setting `lifecycle_authors` (kittrial-5bb.197, slice 6) changes that when an installation turns it on: `reviewed`, `integrated`, `deployed`, `live-verified`, `enabled`, `live` and a release deploy are then accepted only from a listed operator, and `implemented`, `tested` and the task's `lifecycle-scope` only from the task's assignee (compared exactly) or a listed operator. While the setting is OFF the write is not refused and nothing is printed on stderr - all-off is byte-identical to an installation that never had the rule - and `admin.py lifecycle-authors PROJECT` is the read-only report of every recorded fact, its recorder and whether the rule would refuse it. A fact recorded before the setting was turned on is not rewritten and does not stop counting: nothing is migrated. The protocol cannot verify Git ancestry; `integration_commit` remains an assertion the reviewer verifies, exactly like `commit` and `base_commit`.

Integration is decided per scope (ANY-scope, any-pass-wins), so recording a newer lifecycle scope for other work does not make a genuinely integrated prior un-followable. That rule fixes base selection when one commit has several passing scopes: the accepted `base_commit` is the **newest passing** scope's `integration_commit`, so once a second scope records `integrated=passed` for the same commit the older scope's `integration_commit` is **refused** even though that pass is not retracted; conversely a pass recorded earlier under one scope is not undone by a later `integrated=failed` under another scope, and that earlier pass's `integration_commit` is still **accepted**, unless that exact integration commit has been reverted by an explicit revert record (see "Reverting integrated work" below). `integration.newest_fact` reports the newest matching value so this is auditable. With no trusted scoped evidence at all, `integration.fact` is `unknown` and the gate fails closed: there is deliberately no separate "no scoped evidence" fallback branch.

`follows` asserts that the new change builds on the prior revision rather than retracting it: what stays visible for the prior contribution is its **record, commit and relation** in `review TASK`/`brief` under `prior_contributions`, where each replaced revision carries the `relation` (`follows` or `supersedes`) that replaced it as current. Every prior entry also carries the same additive `integration` block as the current contribution, computed from that entry's own FULL commit over the same scopes, so the read says whether the replaced revision is integrated. Its scoped lifecycle facts are not re-scoped: they are valid only under their own lifecycle scope, stay recorded in lifecycle history and `show`/`history`, and disappear from the top-level `lifecycle`/`lifecycle_scope` of `brief`/`work` once the follow-on records its own scope (the per-scope `review.integration` view still sees them). `brief` embeds only a bounded recent slice of `prior_contributions` (a total count plus the last few entries carrying comment_id, commit, relation, timestamp and that `integration` block); read `review TASK` for the complete list. `follows` and `supersedes` are mutually exclusive, and the field is optional so payloads and chains written before it existed keep validating; a first contribution sets both to null. Record the exact new branch/bundle path, commit, base and checksum in every case, even when only the bundle filename changed. Old delivery records remain in history. A new contribution does not resolve feedback automatically.

## The reviewer's part in a capability proposal (kittrial-5bb.179)

A contribution that adds or changes something a user or an agent can rely on carries a
capability **proposal payload file** in its delivery, named in the contribution summary
(conventionally `capability-proposals/<key>.json`, one file per record). The worker does
**not** run `capability propose`: a record written from a lane is in every release's check
set while its work is still in review, so it is checked against main, its pointers are
missing, and it reads `drifted`. The reviewer reads the payload with the change, and the
coordinator writes and accepts it at release, after integration, with the release as
evidence. The reviewer's part is:

1. **Read the named payload files with the diff.** A delivery that claims a new or changed
   capability and names no payload file is incomplete; ask for it rather than approving.
2. **Judge the claim, not the pointers.** The check proves **location only**: that the
   `code`, `tests` and `anchors` pointers resolve at the commit the check runs at. It never
   proves that the sentence is true. The reviewer judges the meaning — whether the summary
   says what the change actually does, and whether the capability is worth claiming at all.
3. **Check the pointers are the right ones.** They must exist at the delivered commit, never
   on a branch still under review, and `tests` must include a test that fails when the
   capability breaks. A regression fails that test; the check still passes, because the check
   proves location only. Approval rests on the change plus
   that test, not on a green check.
4. **Check the payload's field set.** It is exactly `key`, `name`, `aliases`, `summary`,
   `requirements`, `anchors`, `code`, `tests`, `owner`, `tags`, plus `schema_version`,
   `operation_id` and (for a revision) `revision` and `expected_sha256`. Any other field is
   refused, so a payload carrying a "check" or a commit is malformed: the check records the
   commit it was run at, and the coordinator writes the record only after integration.
5. **A removal or weakening is not a contributor's write.** Retiring is
   `admin.py capability-retire`, operator-only, and it needs a successor key. The endpoint
   accepts a contributor's `capability propose` or `capability revise` payload, but the process
   does not use a live write from a lane: the worker carries the payload as a file in the
   delivery, the reviewer judges it, and the coordinator writes it at release. This kit has no
   demotion. The delivery must
   therefore *state* that the entry is to be revised or retired and carry the revised
   payload file or the successor key, for the coordinator to carry out. A delivery that
   silently drops a capability is a change to the index's promise and belongs in the review.
6. **A failing draft does not hold up a release; a failing accepted entry does.** When the
   release is cut, the release is unfinished until `capability-verify` passes for every
   accepted entry; a failing draft is listed in the release record with its key, the missing
   pointers and an owner. Reviewers should not demand that a draft's pointers resolve before
   its work is integrated, and should not accept a draft as if it settled the claim.

## Rollback compatibility of the approve snapshot

An `approve` record may carry an additive `assignee_at_approval` field: the task assignee as it was when the approval was written, stamped server-side so a caller-supplied value is overwritten and the field cannot be forged to open the follow-on gate. It fixes two follow-on-gate defects: an approval that was an assignee self-approval stays refused after the task is handed off, and a reviewer who genuinely approved before later becoming the assignee can still follow on. A record with no usable snapshot — absent, because it was written before the field existed, or an explicit null written while the task was unassigned — falls back to the current assignee, which is the pre-snapshot, fail-closed reading.

**The field is additive for readers, not for writers, and it is not rollback-safe.** The reader in this kit accepts approve records with or without the field, but a kit built before the field existed validates the approve field set *exactly*, so reading a task whose approve record carries `assignee_at_approval` fails the whole chain with:

```text
Malformed contribution-review history; operator reconciliation required
```

Once any approve record with the snapshot has been written, rolling the deployment back to a kit that predates the field therefore leaves every affected task unreadable by `review`/`brief`/`work`. To recover, an operator voids the affected approve comment on the coordination host (`python3 admin.py --root /PATH/runtime void-record ...`) or restores the tolerant reader; the rest of the chain is then readable again. Decide the rollback position before deploying: if a rollback must stay possible, do not write the field yet.

The fully rollback-safe sequence is a staged release: ship a **tolerant reader** first (accept and ignore the optional field, write nothing new), deploy it, and only then ship the **writer** and the gate that reads the snapshot; rolling the writer back to the tolerant reader is then safe. That staging needs two integration cycles, so this change does not deliver it. Deriving the approval-time assignee from native tracker events instead of the payload was also rejected: assignment changes are not present in `bd export --all`, and the Dolt commit timestamps in `bd history` are batched and can be rewritten by a backup restore (kittrial-5bb.44's own 2026-09-27 edits carry 2026-09-29 commit timestamps), so they cannot be ordered reliably against comment timestamps. Until the staged release lands, the snapshot is a deliberate forward-only schema addition documented here.

## The approve record's `approval_basis` (kittrial-5bb.515)

An `approve` record may carry an additive `approval_basis` field: why the server let the approval through. The
two values are `same-person-agent` (approved under the project setting `agent_approval: by-agent`, a
coordinator agent approving another agent of its person) and `same-person-worker-credential` (the same setting,
a coordinator agent approving a worker credential of its own person, kittrial-5bb.519); who set the setting and
when stays in the audit entry). The vocabulary is closed, `validate` refuses any other value, and only the web service writes the
field (`check_write_fields` refuses it from the host `review` action and from `review --file`; the web route
refuses a request body that names it). The projection carries it as `approval_basis` (`basis`, `text`,
`comment_id`, `author`, `timestamp`) only while the approval stands, `brief` prints it on an `Approval basis:`
line, and the task page shows it as its own line apart from the summary. A record without the field is the old
form: its summary is the approver's text, whatever it says, and no basis is shown.

**Which party decides the basis (kittrial-5bb.540).** The delivering author decides it whenever the author is of
the approver's party; the assignee decides it only when the author is independent (`http_authority.by_agent_approval`
walks the author first, and the first basis found stands). So the labels name the KIND of party on the task, with the
indefinite article (r2): "an agent on this task" or "a worker credential on this task". That is true whichever one
decided and whoever else is on the task, and labels are looked up when a record is read, so old records show the new
words too. The sentence form keeps the words it was written with. The web service's text gate refuses, on `approve`,
`recommend` and `contribute`, either sentence and either label as they are now or were before, the "Approval basis"
label followed by a colon anywhere and in any markup, and "Allowed by:" followed by a basis
([HTTP_DEPLOYMENT.md](HTTP_DEPLOYMENT.md), the text gate). The hint in `GET /v1/agents/me/next` comes from the same
decision and names who decided: "by" (or "under") the author's party, or "on a task assigned to" the assignee's.
What a retry after a reassignment is answered is under the approve's retry, below.

Like `assignee_at_approval` the field is additive for readers and not for writers: a kit built before the
field validates the approve field set exactly and refuses a record that carries it. It is therefore released
in two steps, readers (A) and then writers (B), and B is gated by the endpoint listing `approval_basis` for
`approve` in the `optional_fields` of its machine-readable `review` help. See docs/OPERATIONS.md, "The approval
basis field: release order and rollback", for the order and the rollback boundary.

## Reverting integrated work

A revert of already-integrated work is an **explicit, audited record**, not a newer `integrated=failed` lifecycle fact. Only a coordinator/operator may record one, and only on the coordination host. The record is its own reserved machine comment (`Kind: integration-revert-v1`), so it is never part of the `contribution-review-v1` chain and never moves that chain's `previous` pointer:

```json
{
  "schema_version": 1,
  "operation": "revert-record",
  "operation_id": "revert-6f1c9b2ad4e84730",
  "task": "example-task",
  "contribution": "CONTRIBUTION_COMMENT_ID",
  "integration_commit": "INTEGRATION_COMMIT_BEING_REVERTED",
  "revert_commit": "REVERT_COMMIT",
  "reason": "Why the integration is being reverted.",
  "evidence": ["commit:REVERT_COMMIT", "ci:job-1234"],
  "operator": "OPERATOR_ACTOR"
}
```

The `operation_id` must be **unpredictable**: a fresh random value per revert (a UUID or 16 random bytes in hex), never a counter such as `revert-001`. Retrying the *exact* same operation id with the same actor and payload is how an interrupted write is reconciled — the earlier native comment is **adopted** and journaled instead of a second record being written — so a predictable id lets a pre-planted same-author, same-payload comment be adopted by the real write; the intended record is then never written and the planted comment is what the host journals. `evidence` is optional (`revert_commit` is the other allowed form of evidence); every other field is required, `contribution` must name the current or a prior contribution of the task, and `integration_commit` must be the integration commit the shared projection currently reports as that contribution's passing integration — a revert cannot be a silent no-op and cannot be recorded for work that is not integrated. Write one with the operator CLI, which binds the deployment allowlist and the native comment author to the issuing operator:

```text
python3 admin.py --root /PATH/runtime revert-record PROJECT --actor OPERATOR --file revert.json
```

Authorization follows the void-record rule — the record is refused over the contributor review transport (including `review TASK --file`), and a record whose native author is not on the server-side operator allowlist is ignored — but on the SSH/endpoint path the stored native author is the caller's **self-declared** actor, so the author binding alone is not proof that the host issued the record. `revert-record` therefore also writes a **host-issued journal entry**, one JSON per revert, and the reader honours a native revert comment **only** when that entry is present (kittrial-5bb.52 review item `forged-pre-deploy-reverts`):

* the entry lives at `<project>/.integration-reverts/<sha256>.json`, where the name and the entry's `sha256` field are the SHA-256 of the exact canonical payload the native comment carries. It binds the revert identity — task, contribution, integration commit, revert commit, operation id, operator and issuing actor — to the native comment id it was written for;
* the write happens inside the same `.coordination.lock` critical section as the native comment, so only a process on the coordination host can produce it. A contributor who can post a comment (through the endpoint, or through a kit that predates the reserved-prefix guard during a rollback window) cannot write the journal, so such a comment is **ignored**: no revert, no closed follows gate;
* the reader is fail-closed about the journal. A missing, unreadable, symlinked or malformed journal directory means **no revert is trusted at all**, and `apply_revert` refuses before its native write when it cannot persist the entry. A crash between the two writes leaves the native comment inert; re-running the same `revert-record` operation id persists the missing entry and reconciles instead of writing a second comment;
* the journal is part of the coordination sidecar: `admin.py backup` collects it with symlink refusal, `validate_coordination_files` checks the record shape and the `<64 hex>.json` path/hash binding, and `restore-new` validates it before the first write and restores it under `.integration-reverts/`. The pre-fix exposure the P1 probe showed — a forged operator-authored comment becoming a real revert after a roll-forward, closable only by a new commit — is fixed by that entry, not by the reserved-prefix guard alone.

**Deployment order.** The journal path must be whitelisted, backed up and restorable on a host **before** the first revert is recorded there: a host that cannot write and restore `<project>/.integration-reverts/` must not record one, and `revert-record` refuses before its native write when the path is unusable or not writable. **Two-release staging is not required**: the revert record has its own reserved `Kind:` prefix and the journal is a new sidecar path, so an older reader ignores both and this one revision can be deployed, backed up and then used to record reverts. What a rollback does *not* give you is journal protection, so read the next paragraph before rolling back.

**Rollback and restore limits (measured).** Rolling the deployment back to a kit that predates this change (`8e1f9ec`) gets no protection for the revert journal, and a backup taken while rolled back is not interchangeable with one taken forward:

* a rolled-back kit writes no journal entry and honours no revert, so it keeps reporting a reverted contribution as integrated with no warning — fail-open for reverts. Nothing is lost (the native revert comment and the journal files are still on disk), but only a kit with this reader shows the revert;
* the **old** kit's `restore-new` of a **new**-kit backup fails for the whole project with `ValueError: Invalid coordination backup path`, because the sidecar now names `.integration-reverts/<hash>.json` entries its validator refuses. A restore taken during a rollback window must therefore be run with the **new kit's `admin.py restore-new`**, which was verified to work while the deployment serves the old kit;
* a backup taken **by the old kit** while the deployment is rolled back **drops the journal** (its sidecar carries zero journal entries). Restoring that backup after roll-forward leaves every reverted task `integrated`/`passed` with `reverted=False`, surfaced only as an "Integration revert record(s) ignored (malformed, not host-issued)" warning. So keep the pre-rollback backup/sidecar and restore that, **or take a fresh backup with the new kit after roll-forward** before relying on a restore.

The roll-forward direction is safe: the new kit reads the old native records unchanged, and a revert comment with no journal entry stays inert until it is re-recorded with `revert-record` (which journals it) or retracted.

Effect on the projection (`review TASK`, `brief`, `work` and their HTTP equivalents all agree): the named integration commit stops counting as a passing scope for that contribution. `integration.fact` is `reverted` when nothing passes afterwards; `matches_contribution` stays true and `scope` reports the reverted scope, so the record is still visible. The follows gate therefore refuses that base with its existing "not integrated" refusal and writes nothing.

**A revert is never silent.** `integration.reverted` is true whenever a host-issued revert removes an integration commit this contribution recorded, and `integration.reverted_commits` (bounded, with `reverted_total`) names the commits it removed. That flag is deliberately **not** the same question as `fact`: a revert stays visible when another, older passing scope still governs (`fact='passed'` with the surviving scope's commit) and when the newest matching scope records a failure (`fact='failed'`). Every such contribution carries a `reverted` entry in `integration_disagreements` and a warning naming the reverted commit(s), the reported fact/scope and the newest scope, on `review TASK`, `brief` and `work` rows (`brief` and `work` also carry it as a warning). An empty `reverted:false` with no warning was the review's S2/S3 defect. The compact `brief` read embeds only a bounded recent slice of the `reverts` list (`reverts_total` and `reverts_more` carry the rest); read `review TASK` for the complete list, exactly as for `prior_contributions`.

**Re-integration, and the deviation from the task wording.** The task wording said "an integrated=passed fact recorded after the revert re-integrates it". That is inaccurate as written: a passing evidence scope can **predate** the revert, and there is no reliable shared ordering between a lifecycle event and a native comment (see kittrial-5bb.44), so "after" cannot be established. The rule this kit implements — deliberately, and stated here as a documented deviation — is that the revert removes exactly ONE named `integration_commit`: a later `integrated=passed` recording a **DIFFERENT** `integration_commit` re-integrates the work, while a pass under the **same** commit (including a rollback-then-redeploy of the same commit) does **not** clear the revert. Clearing a same-commit revert requires the explicit retraction path below. Reverting the reverted commit again is refused as a duplicate, and an exact retry of the same revert operation is idempotent.

**Retraction.** A mistaken revert is undone with the existing audited operator void route, which accepts a target whose `target_kind` is `integration-revert`:

```text
python3 admin.py --root /PATH/runtime void-record PROJECT --actor OPERATOR --file void.json
```

The void must preserve the revert comment's exact bytes, must follow it in native order, must be authorized by the deployment allowlist exactly like any other void, and the target must be a **host-issued** revert (the journal entry is required) — so a void cannot retract a forged revert, and there is nothing to retract in a bare comment. The retraction is host-issued too: `void-record` writes a second journal entry (`kind: integration-revert-retraction`) binding the void comment to the reverted comment id, after opening the journal directory **before** its native write. The reader excludes a revert only when that host entry exists **and** the native void it names is an applied, authorized void; an unbacked retraction attempt is surfaced in the ignored-records warning and the revert **stands**, because dropping it would fail open. A retraction does not invalidate an earlier approval (it is not a repair of the review chain). An interrupted retraction is completed by re-running the same void operation id.

**Revoking an operator.** `admin.py operators remove ACTOR --confirm-revoke` makes every record that actor authored stop applying. That already covered voids; it also affects the host-issued revert journal in **two opposite directions**, and the interactive refusal (and the warning text) now reports both, exactly as it does for voids: the integration revert records the actor issued **stop applying**, while the retractions the actor issued **also stop applying**, which **re-applies** the reverts they retracted. A revert that is already retracted by another operator is reported as neither. The report is computed as the difference between the reverts honoured under the **live deployment allowlist** and under that allowlist **without** the actor, so it uses the deployment's real authority instead of the revoked actor alone (which would hide another operator's retraction). Each list in the refusal is capped at five entries with `(+N more)`; `operators remove ACTOR --all-revoked` names every affected entry instead (kittrial-5bb.92). Re-adding the operator restores every one of them: nothing is deleted.

**Rollback compatibility of the revert record.** The revert record itself is additive: it uses its own reserved `Kind:` prefix, no existing record schema gains a field, and `review_workflow.records()` matches only `Kind: contribution-review-v1`. A kit built before the revert record existed therefore reads the task completely normally and simply does not know the revert happened — no read fails, no chain is refused, and no operator reconciliation is required. The documented limit is that the older kit is **fail-open**: it keeps reporting the contribution as integrated until it is upgraded (or the kit is pinned forward). This differs from the approve snapshot above, which is forward-only because it added a field to an existing record. With the journal, the same limit applies to the **new** kit reading records written by an old host: a revert comment with no journal entry is ignored, so a revert recorded before this change (or on a host that could not journal it) does not apply and must be re-recorded with `revert-record`, which will journal it (or retracted with a void once journaled). The backup/restore consequences of an actual rollback are in **Rollback and restore limits** above; they are part of this limit, not a separate hazard.

**Known limits (not fixed here).** `lifecycle.integrated` and `lifecycle_matches_contribution` keep their existing meaning: after a revert they can still report `integrated=passed` and `true`, because the scoped lifecycle fact is unchanged — the whole-task lifecycle read is NOT revert-aware. Read `integration.fact`/`integration.reverted` (and the revert warning) for the integration answer. The office WEB UI does not render the warnings list yet, so a reverted task looks unchanged there; that is kittrial-5bb.20 slice 2's work, recorded here so it is not mistaken for a fix. Finally, the journal is a host-side store: a restore that brings back the native comment but not its entry (or the reverse) surfaces the mismatch in the ignored-records warning instead of guessing.

The owner decision on kittrial-5bb.32 (comment 01a0eea4) is to **keep any-pass-wins**. That decision is not changed by this record: a revert subtracts exactly one named integration commit, and a newer `integrated=failed` under a different scope still does not undo an older pass. Because any-pass-wins can leave the newest matching scope disagreeing with the reported fact, that conflict is **warned about** rather than silently resolved: every read whose `integration.newest_fact` differs from `integration.fact` — for the current contribution or for any `prior_contributions` entry — carries the warning text for both facts and both scopes, plus the machine-readable `integration_disagreements` entries (`work` rows carry them as `integration_disagreements`/`integration_warnings`, and `brief` reports the warning text in its top-level `warnings`). Invalid, unauthorized, unhosted or conflicting revert records are surfaced the same way, in an "Integration revert record(s) ignored" warning, instead of being dropped silently.

## The coordinator's recorded hand-back (`assignee-followon-v1`)

A contribution that is integrated while its task is still open used to be the coordinator's move only: close the task, or record what remains (the `.336` rule). The hand-back lets a coordinator record that remaining scope in a way the assignee can act on, without inventing a review item or a sixth contribution-review operation.

**Record kind.** It is its own reserved native comment kind, so no existing review chain, review_state or lifecycle fact sees it and an older kit ignores it completely (rollback-safe, like the revert record):

```json
{"schema_version":1,"operation":"record","task":"TASK","contribution":"CONTRIBUTION_COMMENT_ID",
 "commit":"GIT_SHA","integration":"LIFECYCLE_EVENT_ID","integration_order":2,
 "text":"bounded remaining scope","actor":"COORDINATOR"}
```

A withdrawal is a second record of the same kind with `"operation":"withdraw"`, `"target":"FOLLOWON_COMMENT_ID"` and `"reason"`. The payload is canonical JSON; the record is append-only and nothing rewrites it. The caller supplies only the task and text (record) or the follow-on and reason (withdraw): the server derives the current contribution, the integration record it cites and that record's native order under the project coordination lock, and refuses unless the contribution currently reads integrated. A second open hand-back, a closed task and text over 600 characters are refused. Every refusal ends **"Nothing was written."**

**Authority is a host journal.** The native comment author on the SSH/endpoint path is the caller's self-declared actor, so the record is honoured ONLY when its matching host entry is present and valid:

* the entry lives at `<project>/.assignee-followons/<sha256>.json`, where the name and the entry's `sha256` are the SHA-256 of the exact canonical payload the native comment carries, and the entry binds the comment id it was written for, its task, actor and native order;
* the write happens inside the same `.coordination.lock` critical section as the native comment, so only a process on the coordination host can produce it. A comment posted by any other route (the worker transport, hand-written, a kit that predates this one) is **ignored as a hand-back** and creates no comment attention: its reserved record body remains evidence, as described in [BRIEFINGS.md](BRIEFINGS.md);
* the reader is fail-closed: a missing, unreadable, symlinked or malformed journal directory, or an entry whose payload does not match the native comment, means no record is trusted. An invalid entry is reported as `.assignee-followons/<name>` in the read's ignored list rather than failing the whole read;
* the journal is part of the coordination sidecar: `admin.py backup` collects it with symlink refusal, `validate_coordination_files` checks the record shape and the `<64 hex>.json` path/hash binding, and `restore-new` validates it before the first write and restores it under `.assignee-followons/`.

**Who may write.** A coordinator, on all three routes and through the same library call (`followon.apply`), so the gates cannot drift apart: `POST /v1/projects/{pid}/tasks/{tid}/assignee-followon` and `.../assignee-followon/{fid}/withdraw` through the web's `CAP_COORDINATE` gate, `coordinator followon --file payload.json` on the confined-coordinator SSH surface (a key bound to a principal, whose actor is on the installation's operator allowlist), and `admin.py followon --project PROJECT --actor OPERATOR --file payload.json` on the coordination host for an installation operator with no bound key and no web account. The host command reads the same operator allowlist strictly: `--actor` must itself be on it, the recorded actor is exactly that name, and a payload that carries its own `actor` must name the same one. A non-operator caller, or a payload naming a different actor, is refused before a lock is taken and nothing is written.

**Coordinator grant: intended.** A person with the Coordinator role **and an agent holding that project's coordinator grant** may record and withdraw a hand-back. That is deliberate: a coordinator commonly works through its helper agent on the web, and the grant is exactly the web authority for coordinator writes. A plain worker agent (an agent with no grant), a contributor, and a worker credential are refused before anything is written; on the SSH route the same holds for a non-operator actor. The decision is pinned by `test_a_worker_actor_calling_the_record_route_is_refused_and_writes_nothing` (SSH) and the web route's contributor/grant tests.

**When it moves the task.** The one applicability function is evaluated from the same native snapshot plus the journal, and the record applies only when ALL of these hold: the task is open; the cited contribution is still the current one; the effective review state is integrated (any-pass-wins, not reverted); the cited integration record is still present for that contribution at the native order the record carries (a later attestation for the SAME commit adds a newer event and does **not** un-address the hand-back); it is the newest valid record and no valid withdrawal targets it; and no checkpoint disposition has resolved or superseded it. A missing or unknown citation is never guessed: the record reads `ended` and the move is unchanged.

While it applies, `work`/`brief`/`review`/`lanes` read the move as the assignee's: `next_actor` is `assignee`, `whose_move` is `you` for the assignee's own queue and for its lane row, and `next` quotes the recorded text once (escaped exactly as checkpoint wait text is, bounded to 600 characters). The row and brief carry one additive `followon` block `{id, actor, recorded_at, text, state, applies, why}`. The wait needs no new rule: `waiting.movement` already selects `whose_move: you`, and `MOVE_FIELDS` is deliberately unchanged, so the move flip alone wakes the assignee and a re-record cannot silently edit the text.

**How it ends.** Three explicit ends: (a) the assignee dispositions it in a checkpoint's `directions` field with the entry's full digest and evidence; acknowledgement alone, or an edited body whose digest no longer matches, does not end it. This route exists only where `checkpoint_provenance_writes` is on; where it is off, `work` and `brief` say plainly that the checkpoint route is unavailable rather than offer a command that would be refused; (b) the coordinator withdraws it with a journal-anchored withdrawal record, which is the coordinator's own `superseded` disposition of the direction, so the brief stops listing it and the hand-back no longer holds the assignee move (a newer unacknowledged comment can still require attention); (c) a new contribution becomes current, or the task closes. A plain reply comment ends nothing.

**Relation to directions and review items.** The hand-back IS one kind of direction: a coordinator note the assignee must disposition, digest-checked, resolved in the same checkpoint `directions` field. The journalled, gated record holds the assignee move until it is explicitly resolved or otherwise ends. Independently, a newer ordinary coordinator comment on an open assigned task makes reading and acknowledging that comment the assignee's move, as described in [BRIEFINGS.md](BRIEFINGS.md). A checkpoint can consume that comment attention without resolving a journalled hand-back. It creates no review request, adds no pending item, changes no contribution field and enters no review chain; `pending_review_items` is untouched and it cannot be answered with a `respond` record.

**Staleness and reads.** The journal lives outside the tracker, so a journal write does not move the export. Every journal read is its own fresh read of the project directory: it is never served from, keyed on, or cached with the export rows, never gated on a dolt commit or an export snapshot, and the work queue reads it once per page (separate from the row read). A coordinator's own write drops that principal's HTTP read cache so they see it at once; another principal can keep a cached queue row for the cache TTL (20 seconds in the HTTP backend), so the move flip may take that long to appear for them. That is the same bounded staleness the revert journal already lives with and is immaterial to a blocking wait.

**Deployment order.** The journal path must be whitelisted, backed up and restorable on a host **before** the first hand-back is recorded there: a host that cannot write and restore `<project>/.assignee-followons/` must not record one, and the writer refuses before its native comment when the path is unusable or not writable. Two-release staging is not required: the record has its own reserved `Kind:` prefix and the journal is a new sidecar path, so an older reader ignores both. Rolling the deployment back to a kit that predates this change gets no journal protection (it ignores the record entirely, so the `.336` coordinator move stands), and a restore taken while rolled back must be run with the new kit's `admin.py restore-new`; a backup taken by the old kit drops the journal, making every recorded hand-back inert until it is re-recorded.

## Read what each round settled

`review TASK --rounds` is a read-only, newest-first projection of the existing contribution-review chain. It writes no comment, label, checkpoint or other record. Bare `review TASK` remains the current-state read and `review TASK --file payload.json` remains the write route.

Each round names its contribution record, commit, base, delivery, supersession/follow-on relation, disposition and next contribution. A later `supersedes` contribution marks the prior round `superseded`; a later `follows` contribution marks it `followed`. Its `outcome` names the settling review operation and record; `review_state` is computed through the same shared effective projection as `review TASK`, including scoped integration evidence. Requested items carry severity, state (`open`, `answered`, `settled`, `withdrawn`, `superseded` or `unknown`), response/resolution reason, evidence pointer and record. Attestations belong to the contribution they name. Holds still open at a round are listed on that round, including holds carried from an earlier contribution; a hold's `released_by` and `release_reason` name a release recorded by that round. A later release does not rewrite the earlier round's historical open-hold view.

The answer contains at most 20 rounds, 50 items per round, and 10 attestations and 10 holds per round. `rounds_omitted`, `items_omitted`, `attestations_omitted` and `holds_omitted` count anything outside those bounds. User-written text is terminal-escaped and clipped to 200 characters without splitting an escape; evidence pointers are preserved up to 240 characters with the same boundary rule. The `text` rendering folds embedded newlines so a field cannot forge another line. There is no whole-answer byte cap: these structural bounds can still produce a multi-megabyte answer, and `text` repeats much of the structured content. `coverage.records` and `coverage.malformed` describe the scanned chain. `coverage.proved` is false for malformed or unlinked history: every round's item states become `unknown`, while the latest round's `outcome` becomes null and its `review_state` becomes `unknown` rather than being guessed.

At the endpoint, only `review TASK --rounds` takes the project lock shared. Bare `review TASK` and the `--file` write route keep the exclusive lock.

## Request changes and respond

A reviewer records requests against the **current contribution comment ID**:

```json
{
  "schema_version": 1,
  "operation": "request-changes",
  "operation_id": "review-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "items": [{"id":"fix-1","text":"Describe the required correction and acceptance."}]
}
```

Submit with the same `review TASK --file` command. This removes a legacy `review-ready` label and projects `changes-requested`, independently of any older checkpoint. The task must be open. Pending items remain visible across subsequent checkpoints and contribution revisions.

After publishing a corrected contribution, its assigned owner explicitly responds:

```json
{
  "schema_version": 1,
  "operation": "respond",
  "operation_id": "response-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "resolutions": [{"request":"REVIEW_REQUEST_COMMENT_ID","item":"fix-1","reason":"What changed or why the request is superseded.","evidence":"Exact commit/test/decision evidence."}]
}
```

Responses are owner assertions, not reviewer acceptance. When all requests have explicit responses, the contribution returns to `awaiting-review`. A reviewer may accept using an `approve` operation with the same common fields plus `contribution` and a `summary`. Approval requires no unresolved requests and refers to the current contribution. It projects `awaiting-integration`; it does not set reviewed/integrated/deployed lifecycle facts. A new contribution requires review again. Review participation remains subject to project policy; actor names are attribution, not verified authority.

**Known limit: variation selectors are refused in every review text field.** Write-path text validation refuses control, bidi, zero-width and tag characters, and also the variation-selector block `U+E0100`-`U+E01EF`. That last range is what a CJK ideograph carries when it is written with an ideographic variation sequence (for example `U+845B` + `U+E0100`), so such an ideograph is refused in **every** review text field - a `summary`, a `reason`, a request item `text`, a resolution `reason`/`evidence` - and it applies to the **legacy** operations too, `contribute` and `approve` included, with `review_workflow_writes` off. This is deliberate (the range is indistinguishable from a hidden tag character at the byte level and the task asked for it), but it is a real limit: an author who needs that variation selector must write the base ideograph without it. The rule is enforced on the write path only, so a record written before it existed still reads.

**Over HTTP the review payload is exact.** `POST /v1/projects/{project}/tasks/{task}/reviews` accepts only the canonical fields for the operation, plus the transport's `task_id`/`actor`, the web page's presentation fields (`contribution_revision`, `contribution_commit`) and, on a contribution, the legacy `bundle_sha256`/`branch`. A key whose **value is null** is treated as **absent**: it is neither forwarded nor counted against the operation's field set, so a client that sends every optional field as null - the released `http_client.Client` at `cbf6d01` and `b0a4fbd` puts one fixed 16-key union in every body - gets the operation default instead of a refusal (kittrial-5bb.110 items 1 and 2). `previous` on a `recommend` is accepted and ignored: a recommendation is a record beside the chain and carries none, but the released clients send the key for every operation. An unknown **non-null** key, or a canonical field on the wrong operation (a top-level `severity`, a `disposition` on a `request-changes`), is refused with **422** instead of being dropped and answered 201; an `operation` sent as a list or object is **422**, not 500; an unsupported operation is refused with a fixed sentence that never echoes the caller's value; and the unknown-field refusal names at most five fields, echoes a name only when it is a plain identifier (anything else reads `<non-identifier name>`) and reports the rest as `(+N more)` (kittrial-5bb.110 item 4).

`request-changes` also accepts an **optional** `summary` (1..1200 characters). It used to reject the field, so a reviewer's reasoning had to sit in a separate unlinked comment. The summary is stored on the request record and returned in structured form: every `pending_requests`/`note_requests` entry carries it as `summary`, so `review TASK` and `brief` show why the changes were asked for without reading raw comments:

```json
{
  "schema_version": 1,
  "operation": "request-changes",
  "operation_id": "review-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "summary": "Why these corrections are required, kept with the request.",
  "items": [{"id":"fix-1","text":"Describe the required correction and acceptance."}]
}
```

### Item severity: blocking or note

An item may carry `severity`:

```json
{"id":"fix-1","text":"Describe the required correction.","severity":"blocking"}
{"id":"nit-1","text":"Optional readability suggestion.","severity":"note"}
```

`blocking` is the default when the field is absent, so every item written before severity existed keeps blocking approval. Only a **blocking** item holds up approval and appears in `pending_requests`; a `note` is reported separately in `note_requests` and never blocks. Both lists carry the same per-item fields (`request`, `item`, `text`, `severity`, `summary`, `contribution`, `author`, `timestamp`); `summary` is the requesting review's optional summary (`null` when the request carried none), so `review TASK` returns the reviewer's reasoning in structured form instead of leaving it only in history and raw comments. At most 20 unresolved items of either kind are allowed.

A reviewer can also **resolve or downgrade their own item** without the task owner, using `resolve-item`. The operation names the request record and the item, and requires the caller's native author to be that item's requester; anyone else is refused (the task owner uses `respond`):

```json
{
  "schema_version": 1,
  "operation": "resolve-item",
  "operation_id": "resolve-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "request": "REQUEST_CHANGES_COMMENT_ID",
  "item": "fix-1",
  "reason": "Why the request no longer applies.",
  "disposition": "resolved"
}
```

`disposition` is optional and is `resolved` (default) or `note`: `note` downgrades a blocking item to a non-blocking note instead of removing it. The record stays in the chain either way.

**The requester match is a normalised attribution key, not verified identity.** `resolve-item` (and only `resolve-item`) compares the caller's **self-declared** native author to the item's requester with the same normalisation the follow-on gate uses: case-folded with any `/`-namespace suffix dropped. `RITA`, `rita/anything` and `rita` are therefore all accepted as the requester, and the stored record then reads as the reviewer's own resolution of their own item. Nothing verifies who actually ran the command: this is the self-declared-actor limit tracked as kittrial-5bb.106, and it is a deliberate narrowing of the review workflow, not an identity system. Every other authority decision in this document (withdraw, decline, request-review, coordinator actions) compares an actor label the caller supplied just as directly.

**`approve` itself does not refuse the contribution's author.** Any actor the transport accepts may record an `approve` on the current contribution, including its author and the assignee: the projection only requires that no blocking item is unresolved. What refuses a self-approval is the **additive `follows` gate** below, which is evaluated only when a later contribution declares `follows`. A first contribution, a `supersedes` revision and integration are not gated on the approval's author, and the HTTP path's `CAP_APPROVE` capability is the only route where approval authority is authenticated.

**Two per-installation settings change that for the host route (kittrial-5bb.197, slices 6 and 7 of the coordinators design).** Both are OFF unless an installation turns them on, so the paragraph above is still what an installation that configures nothing gets. `independent_approval` is the task's rule 3, both halves: it refuses an `approve` from the same **party** as the contribution's author or the task's assignee (equal known principals OR equal normalised names: case-folded, a `/`-namespace suffix dropped), and it refuses `reviewed`, `integrated` and `merge-acquire` unless the **current** contribution carries a validated approval from another party - an approval of a superseding contribution does not carry over. `coordinator_writes` refuses `approve` and `merge-acquire` from any actor that is not a listed actor of the project: an actor on the installation's operator allowlist, or an actor of a listed operator's principal in that project (the `owners` map of the project's session registry). The same one rule for "listed" is used by `lifecycle.py`. Both refuse **before any native write**, and both name the setting, so the retry is the same operation; a record that was already written while the setting was off keeps reading as it did, and nothing is migrated. The web route keeps its own authority model: a signed-in owner, a coordinator by role, or an agent that holds the project's coordinator grant may approve through it under `coordinator_writes` (the endpoint reads that authority again from live state; an agent without the grant is refused), while `independent_approval` still refuses an owner's approval of their own contribution and names the setting. `work` and `brief` carry caller-relative waiting text: the independent-party sentence only for the author/assignee when the rule is on, otherwise the next-move explanation. An unreadable registry refuses independent-approval writes before any effect; reads remain available. No contribution means no reviewed/integrated fact or merge slot under the rule. See [the coordinator rules](OPERATIONS.md#the-coordinator-rules-who-may-write-which-fact-and-who-may-approve). Over an unbound key these rules attribute but do not authenticate anybody: bind the keys and principals first.

### Withdrawing or superseding a contribution

A contribution that is no longer to be reviewed can be closed out by its **author** or by a **coordinator** (an actor on the server-side operator allowlist) with `withdraw`:

```json
{
  "schema_version": 1,
  "operation": "withdraw",
  "operation_id": "withdraw-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "reason": "Superseded by a re-scope; a different change is needed.",
  "disposition": "withdrawn"
}
```

`disposition` is optional and is `withdrawn` (default) or `superseded`. The operation closes the contribution's review requests and `review TASK` then reports `review_state` `withdrawn` or `superseded` plus a `withdrawal` block naming the record, reason, author and timestamp. Approval is refused on a withdrawn revision; the only way back into review is a new contribution, which clears the withdrawal. The record stays in history for audit. Over HTTP a null optional field is treated as absent, so a client that sends `"disposition": null` gets the `withdrawn` default; the canonical writer itself **refuses** an explicit null `disposition` (null is neither `withdrawn`/`superseded` nor `resolved`/`note`), and a record an older kit already stored with a null disposition reads as the operation default - a defined state, never `None` (kittrial-5bb.110 item 2). For `resolve-item` that default is **`resolved`** (`review_workflow.RESOLVE_DEFAULT`), whatever the item's severity: a stored null resolve disposition removes a `blocking` item from `pending_requests` and a `note` item from `note_requests`, and never downgrades or re-reads one as the other.

Three rules keep a withdraw from becoming a way around review:

* **It carries the unresolved items forward.** A withdraw does **not** clear the contribution's `pending_requests`/`note_requests`; the task's NEXT contribution carries them, exactly as a `supersede` revision does. Without that, withdrawing and re-contributing at the same commit would read `awaiting-review` with no pending items and an unrelated `approve` would be accepted - a second route around the blocking items that left no per-item answer. The items stay visible on the withdrawn revision too (`review_state` is still `withdrawn`/`superseded`, with the items listed), and after the new contribution the state is `changes-requested` until the owner responds.
* **A closed, withdrawn task with a blocking item stays in `work` for the same reason**, and its **one** way out of work is to deliver a new revision: `contribute` again on the closed task (a new revision clears the withdrawal and re-opens review). `work` keeps listing it so the unresolved item is not lost when the task is closed, but it is not an actionable reviewer entry: a closed task takes no `request-changes`, `request-review` or `decline-review` until it is explicitly reopened, and a `respond` on the withdrawn revision cannot settle an item that is already final. This is the only exit; do not read the queue entry as an invitation to review.
* **An integrated contribution cannot be withdrawn.** Once the contribution reads `integrated` (a trusted scope records `integrated=passed` for its FULL commit) the withdraw is refused before any write. Otherwise the read showed `withdrawn` with an integration block still saying `passed` and matching, the task left `work --state integrated`, and a following contribution was refused as not approved, so the task could no longer take a second delivery. Withdrawing an approved-but-unintegrated revision is still allowed.
* **A second withdraw on the same contribution is refused.** The disposition is decided once. On the read path a chain that already holds two withdraw records stays readable: the **first** disposition stands and the ignored record is named in a warning, so a later record can never flip `withdrawn` to `superseded` (or back).

**Withdrawal does not stop integration being recorded.** The integration fact is scoped lifecycle evidence, not part of the review chain, so a `integrated=passed` recorded after a withdraw is still recorded. `review TASK`, `brief` and `work` then report the withdrawal **with a warning** (`integration_disagreements` kind `withdrawn-integration-passed`, and a matching warning line naming the withdraw record, the commit and the scope), and the operator decides whether the integration stands and the task needs a new revision or the integration commit is removed with `admin.py revert-record`. A withdrawn contribution with a passing integration block is never shown without that warning.

**Closing a task removes review and integration invitations.** Closed `awaiting-review`, legacy `review-ready` and approved-but-unintegrated tasks leave `work`, the web queue, My work and agent attention. This applies to every installation with writer switches OFF too. Direct `review TASK` and `brief` retain the approval, contribution and separate lifecycle evidence; a closed approval has no next-action actor or invitation to integrate. Closed tasks with outstanding `changes-requested`, a final withdrawn/superseded contribution with a blocking item, or malformed review history remain visible. Closure is not approval or integration, clears no records or feedback, and changes no authority for historical lifecycle backfill.

### First-class review requests

Independent review is requested on the contribution itself instead of a hand-made review-assignment task. The current task owner (or a coordinator) records `request-review`, naming the reviewer:

```json
{
  "schema_version": 1,
  "operation": "request-review",
  "operation_id": "request-review-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "reviewer": "REVIEWER_ACTOR",
  "summary": "Optional pointer to what needs independent review."
}
```

The optional `summary` is bounded to 1200 characters. An open request appears in `review TASK` as `pending_review_requests` and puts the task in the **named reviewer's** `work --mine` queue even though they are not the assignee; it is not in any other actor's queue. A reviewer named for an already-open request is refused as a duplicate, a request for a revision a new contribution replaced is dropped with it, and the self-approval refusal is unchanged: `request-review` refuses to name the contribution's own author as the reviewer, and the additive follow-on gate below still refuses an approval by the contribution author or the assignee. The reviewer field is an actor identity, so `@` and `/` are accepted (for example `alice@host`, `team/alice`); the narrower comment-id shape used elsewhere is not applied to a person.

**A queue row that is a review request says so.** Two additive `work` item fields: `review_requests` lists the open requests naming the **calling** actor (request id, reviewer, contribution, summary, author, timestamp), and `review_request` is true when the row is in that caller's queue because they were named rather than because they own the task. `work --help` lists both under `item_fields`.

**A request closes four ways.** The named reviewer's own `approve` or `request-changes` on the same contribution closes it (as before); **any** `approve` on the current contribution closes every request for it, so a request cannot stay open after another reviewer approves; closing the native task closes them too (`projection` reads the task status, so `review TASK`, `brief` and `work` all report no open request for a closed task, and a new `request-review` on a closed task is refused with the "Reopen the closed task explicitly" rule); and the named reviewer can **decline** their own request with a new gated operation:

```json
{
  "schema_version": 1,
  "operation": "decline-review",
  "operation_id": "decline-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "request": "REQUEST_REVIEW_COMMENT_ID",
  "reason": "Out of my area; ask someone else."
}
```

Only the named reviewer may decline (normalised attribution key); anyone else is refused, and the declined request is returned additively as `declined_review_requests` (request, reviewer, reason, author, timestamp) so the closure is not silent.

**Open requests are capped per requester.** One actor may hold at most **10 open review requests at a time, counted across every task in the project**: an 11th is refused before any write, naming the requester's current count and the cap. That is the abuse path where one actor put 25 tasks into another's `work --mine` queue in 71 seconds. The count reads every task's chain and ignores a chain it cannot parse, exactly as `work` treats an unreadable row; a declined, closed or otherwise settled request frees a slot.

### A reviewer's recommendation

A reviewer who finds nothing to change, and who may not approve (a reviewing agent may not, unless it holds its project's coordinator grant on the web route), records a **recommendation**. It is advice to whoever approves. It is never an approval.

```json
{
  "schema_version": 1,
  "operation": "recommend",
  "operation_id": "recommend-001",
  "task": "example-task",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "commit": "THE_CONTRIBUTION_COMMIT",
  "verdict": "approve",
  "summary": "What was checked and what was not.",
  "items": [{"id": "naming", "text": "An optional note for the approver."}]
}
```

Sent with `review TASK --file payload.json`, like the other review operations. It takes no `previous`.

**What it is.**

* A record of its own kind (`Kind: review-recommendation-v1`), stored as a comment on the task **beside** the review chain. It is not a link in the chain.
* It names the contribution's comment id and the contribution's commit. Both must be the task's current ones.
* `verdict` is `approve` only. A reviewer who wants changes uses `request-changes`.
* `summary` is 1 to 1200 characters. `items` is 0 to 20 notes, each with an `id` and a `text` of at most 1000 characters. The payload is at most 24 KB. `review --help` lists these.
* Text with control or format characters (a bidi override, a zero-width character) is refused.

**What it does not do.**

* It does not change the review state, so the task stays `awaiting-review`.
* It does not move `latest_comment_id`, so an owner's `approve` with the contribution as `previous` is not stale.
* It does not make approval allowed and does not resolve or create an item. Nothing in the approval rules reads it.

**Who may write one.** Anyone who may write on the task, except the contribution's author and the task's assignee (compared with the name rule of the follow-on gate, so an agent of the same owner under another session id is the same author).

* **The author rule is applied when a recommendation is written and again every time it is read.** A record by the contribution's author is never shown, however it reached the task. That is what stops a forged or natively written self-recommendation from displaying.
* **The assignee rule is applied when it is written and is not re-checked on read.** The reader sees only who is assigned now. If the task is later reassigned to someone who had already recommended it, their honest recommendation must not disappear.

**Independence by person, over HTTP only.** The rule above compares actor names. A person and their agent have different names, so over SSH the kit cannot tell that a recommender is the owner of the agent that delivered the work. The web service knows who owns each agent, and it also refuses (403) a recommendation from:

* the person who owns the agent that authored the contribution or is the task's assignee;
* another agent owned by the same person as the author or the assignee.

The web service applies the same rule when it reads, in the brief and in the queue alike: a record by the contribution author's own person is left out of the brief's `recommendations` and of a row's `recommended_by` (queue rows carry `contribution_author` for this). **A mixed installation.** A queue row that does not say who delivered comes from an endpoint older than this rule, under a newer web service, during a staged upgrade or a rollback. The service cannot tell whose recommendation is independent of the delivery, and it does not guess from the task's assignee, who may have changed since. On such a row it counts **no recommendation at all**: the queue row, My work and the agents' next actions show none (`recommended_by` empty, `recommended` false, no `review-recommended` action) until the endpoint is updated. This replaces, for such rows only, the earlier fall-back to the assignee; a row that names the author behaves exactly as described above. The brief names the contribution's author on every endpoint, so it still shows an independent recommendation, and an owner can approve from there. One thing stays visible on a mixed installation: a delivery whose task was reassigned or unassigned afterwards is offered as `to-review` to the agent that delivered it and to its owner's other agents, because the row names only the new assignee; their recommendation is refused with 403 and nothing is written. **A reviewer who has already recommended a delivery is not asked again**: the names the service did not count stay on the row as `recommended_unchecked`, and they answer the one question it can answer whoever delivered, namely whether this reviewer (for an agent's next actions) or this person (for My work) has recommended it already. They do not make the delivery read as recommended, for the owner or for anybody else. The field is absent on a row that names the author. A brief whose contribution names no author is compared with the task's assignee, and one with neither shows no recommendation. When the newest standing recommendation is left out, the brief shows the newest of the others in its place. The canonical read returns the five newest in full; if all five are left out, a sixth is named in `recommendations` and its text is in the task history. `review`, `brief` and `work` over SSH show every recommendation that passes the name rule. **SSH and HTTP readers agree on the assignee:** neither compares a standing recommendation with the task's current assignee. Over both, a recommendation by the assignee's person is refused when it is written, and one written before a reassignment stays shown after it.

Over HTTP a refused recommendation says which rule it hit: the 422 message is the canonical sentence (for example "The recommendation names a commit that is not the current contribution's commit; re-read the review before recommending"). A field the operation does not take (`approved`, anything made up) is refused by the one rule for every review operation: "Unsupported review payload field(s) for recommend: ...", naming at most five, plain identifiers only, then "(+N more)". A field sent as null is absent, and `previous` is accepted and ignored for a recommendation, because the released client sends both for every operation.

**When it stands.** A recommendation is shown only while all of these hold:

* the task is `awaiting-review` and not closed;
* it names the current contribution and that contribution's commit;
* it was written after the contribution;
* no `approve` or `request-changes` on that contribution was written after it.

A new revision, a decision or a withdrawal of the contribution makes it lapse.

**One standing recommendation for a contribution from each reviewer (kittrial-5bb.154).** While a recommendation stands, a second one for the same contribution by the same reviewer is refused and nothing is stored: `NAME has already recommended this contribution, and that recommendation stands until the contribution is revised or decided. To ask for changes instead, request changes: the recommendation then stops counting. A recommendation cannot be withdrawn.` "The same reviewer" is the same actor by the name rule in the canonical action (over SSH), and the same PERSON in the web service: the reviewer, the person who owns the agent, or another agent of that person (409, with `detail.recommended_by`). The web service compares against EVERY standing recommendation of the contribution, not only the twenty a read lists, so a person whose record is not among the newest twenty is refused too. An exact retry is answered as recorded and writes nothing again, whatever Idempotency-Key it arrives under: the same operation id with the same record reconciles, and the same operation id carrying other content is refused as an operation id already used. A recommendation by another person is a second voice and is stored.

**An approve's retry when the basis moved (kittrial-5bb.540).** An approve's exact retry reconciles like a recommendation's while its basis is unchanged: the same key after an uncertain `503` answers `201`, and the same operation id under a new key answers `201` with `reconciled: true`. If the task was reassigned between the approve and its retry, so that the basis would now be different, the first record and its basis stand on every path and nothing is written again, but only a retry under the same `Idempotency-Key` whose first answer the service kept is answered as recorded (`201`, the same body). After an uncertain `503` the same key is answered `422` ("Operation identity reused with a different request"); the same operation id under a new key is answered `422` ("Operation ID already used with different payload or actor"); and a task reassigned to the approver's own work answers `403` (with the same key and a kept answer, it is still `201` first). After any of these, re-read the brief: the approval is recorded.

How a reviewer changes their mind:

* **From recommending to asking for changes: `request-changes`.** Any reviewer may, not only an owner. The recommendation stops counting at once, for every reader: the brief, the queue row, My work and the agents' actions. After the contributor has responded, the contribution awaits review again and the reviewer may recommend it again; the earlier one does not come back.
* **A revised contribution is a new contribution.** Every recommendation of the earlier revision has lapsed, and the same reviewer may recommend the new one.
* **From a mistaken recommendation to none: there is no such operation.** A recommendation cannot be withdrawn or voided; it lapses at the next decision or revision. A reviewer who recommended by mistake and does not want changes either tells the owner, who decides: a recommendation is advice to the owner, never a decision. **For the owner:** treat a recommendation that is followed by a comment from the same reviewer taking it back as taken back, although every reader still counts it; `request-changes` is the only record that stops a recommendation counting.

Records written before this rule are read as before: where one actor has two standing ones, the newest replaces the earlier in every reading.

**Where it shows.**

* `review TASK` and `brief TASK`: `recommendation` (the newest standing one, in full, or `null`), `recommendations` (each standing one's comment id, author and time, newest first, at most 20; the five newest also carry their verdict, summary, items, contribution and commit) and `recommended` (true or false). While at least one stands, the JSON also carries `recommendation_keys`: every standing one's `author` and `operation_id`, newest first, **not** cut at 20 — the same records `recommendations` names, for a writer that must tell an exact retry from a second one by the same person. The web service's brief route keeps it for its own write check and does not send it to a page.
* `work`: each item carries `recommended`, `recommended_by` and `contribution_author` (who delivered the current contribution).
* An agent's next actions over HTTP (`GET /v1/agents/me/next`): `to-review` for a contribution it could itself recommend, and `review-recommended` for an agent whose owner can approve. See HTTP_DEPLOYMENT.md, "What an agent is told to do next".
* Over HTTP: the same operation on `POST /v1/projects/{id}/tasks/{task}/reviews` (the `reviews` capability; a viewer is refused). The task brief's `review` carries `recommendation` and `recommendations`; rows of `GET /v1/projects/{id}/queue` and of `/v1/me/work` carry `recommended` and `recommended_by`, and a recommended contribution comes first among those of its project that await review.
* The web interface shows it on the task page above the owner's review form, and marks the row in the Reviews list. A member who can review but is not an owner gets a form to record one.

**Compatibility.** No write switch. A kit that predates this ignores the record: its `review`, `brief`, `work` and `history` reads of a task that carries one are unchanged (`history` lists it as an ordinary comment). The older kit does not reserve the prefix, so on that kit anyone could post a raw comment that starts with it. This kit shows such a comment only if it is a fully valid record that passes every rule above, which is what this kit would have accepted. The reader applies the legacy plain-text set: a record whose summary or note holds a control, bidi, zero-width or other character in that set is never shown, whoever wrote it. A stored record carrying a character added only to the expanded write set remains readable.

**Known limits.**

* There is no operator command to void a recommendation. A wrong one lapses at the next decision or revision, and its author can replace it.
* When an operator voids a decision (`admin.py void-record`), a recommendation written before that decision stays hidden, because the reader counts the voided decision's position. The reviewer records it again.
* A recommendation is not a review request and does not close one.

### Verifier attestations: what a verifier actually observed

A declared delivery is what the contributor **says** they delivered (`contribution.commit`,
`base_commit` and, for a bundle, `delivery.sha256`). Verification is a separate, append-only
record of what somebody **observed**, so the declaration is never silently rewritten:

```json
{
  "schema_version": 1,
  "operation": "attest",
  "operation_id": "attest-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "verdict": "verified",
  "commit": "THE_OBSERVED_DELIVERED_TIP",
  "base_commit": "THE_DECLARED_BASE_COMMIT",
  "method": "bundle sha256 + git rev-parse of the imported tip",
  "reason": "Checksum and tip matched the declared delivery.",
  "sha256": "THE_OBSERVED_BUNDLE_SHA256",
  "bytes": 4096
}
```

`verdict` is one of `verified`, `failed` or `unknown`; `sha256` and `bytes` are optional, so
a remote delivery (which has no bundle bytes) is attested without inventing them.

* **What the kit itself checks, exactly.** The `attest` operation reads no bundle, computes
  no hash and runs no git. On the write path it checks the record's shape and plain text, and
  for a `verified` verdict it checks that the observation matches the DECLARED delivery: the
  observed `commit` is the declared delivered tip, `base_commit` is the declared base, and for
  a bundle the observed `sha256` equals the declared `delivery.sha256` with a positive `bytes`.
  It cannot know that a commit exists anywhere or that a bundle exists at all, so a `verified`
  record naming a well-formed commit that exists nowhere is accepted when it matches the
  declaration. **The host command is what makes the observation real**: a listed verifier runs
  ```
  python3 admin.py attest-delivery PROJECT --actor VERIFIER --task TASK \
      --bundle /path/to/delivered.bundle --reason "..." [--verdict verified|failed|unknown]
  ```
  on the coordination host. It reads the bundle file itself, computes its byte count and
  SHA-256, lists the refs the bundle advertises with `git bundle list-heads`, takes the
  observed commit from those heads (or from `--commit`), and writes the `attest` record from
  those values. **Order and bounds.** The command authorizes the caller FIRST (a listed
  verifier or listed operator that is not the author's or the assignee's party), then opens
  the path WITHOUT following a symlink, requires a regular file, requires the git bundle
  signature line BEFORE hashing anything, hashes in blocks under a stated 2 GiB limit, bounds
  `git` with a 60-second timeout, and records nothing for a file that is not a git bundle. It
  only ever reads a LOCAL bundle file: it never contacts a remote, so it refuses to attest a
  contribution whose declared delivery is `remote` (attest that one on the host review
  transport). Omitting `--operation-id` uses a stable `attest-delivery-<hash>` id, so an
  interrupted run retries as the same record. A verifier who records an attestation without
  such an observation records a claim, not a proof.
* **`failed`** states a delivery that was positively disproven. It needs a reason, and it
  holds the contribution from integration (the `held` state below) until a later attestation
  or a corrected delivery supersedes it.
* **`unknown`** is the honest reading for a delivery a verifier could not reach (for example
  remote credentials unavailable). It needs a reason, it is surfaced on every read with a
  warning, and it is never promoted to a pass. `unknown` does **not** by itself hold a
  contribution: it is explicit and visible, and a coordinator decides what to do with an
  approved contribution whose remote could not be read. Only an explicit hold or a positively
  `failed` attestation holds.
* **Who may attest.** Only a listed verifier (the deployment `verifiers` list) or a listed
  operator (the one `listed_operator_actor` rule), never the contribution's author or the
  task's assignee, or a party of either; an unlisted contributor cannot record any verdict,
  including `failed`. The party comparison is **not** one of the switchable coordinator rules:
  the project's actor-to-principal map is read for `attest`, `hold` and `release-hold` whatever
  `coordinator_writes` and `independent_approval` say, on the endpoint route and in
  `admin.py attest-delivery` alike, so "never their party" holds by default. If the session
  registry exists but cannot be read, the write still compares names and **says in its answer
  that parties could not be compared** (`warnings`), rather than silently dropping the principal
  half. A `failed` attestation is cleared only by a later attestation from a
  listed verifier or operator, or by a superseding revision that then needs its own
  attestation. The three operations are host-only: the web route refuses `attest`, `hold` and
  `release-hold` with a sentence rather than mapping them to a capability.

`commit` and `base_commit` are validated as exact 40- or 64-hex object ids, so an abbreviated
hash is refused at the record's own boundary; whether a well-formed hash names a real object is
a matter for the verifier's observation, not for the record's shape. `review TASK` returns the newest
attestation for the current revision as `attestation` (with `verified`, `problems`, `author`
and `timestamp`), a bounded `attestations` audit list, and the one-word `verification` reading
(`verified`, `failed`, `unknown`, or absent when the contribution carries no attestation,
which reads the same as `unverified`). A stored record whose observation no longer matches the
delivery is demoted to `unverified` with `problems` on read; it is never counted as a pass. An
attestation never changes the declared delivery and never by itself makes a contribution
integration-ready. The keys are present only when they carry something, so a chain written
before these operations existed reads exactly as it did before them.

### Explicit integration holds

A hold is an audited coordinator control that says "do not integrate this yet", separate from
the reviewer's `request-changes` items:

```json
{
  "schema_version": 1,
  "operation": "hold",
  "operation_id": "hold-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "reason": "Checksum reviewed by hand; not release-ready."
}
```

and the release names exactly one open hold:

```json
{
  "schema_version": 1,
  "operation": "release-hold",
  "operation_id": "release-hold-001",
  "task": "example-task",
  "previous": "LATEST_WORKFLOW_COMMENT_ID",
  "contribution": "CURRENT_CONTRIBUTION_COMMENT_ID",
  "hold": "HOLD_RECORD_COMMENT_ID",
  "reason": "Hold cleared after re-verification."
}
```

* **A held contribution never reads `awaiting-integration`.** An APPROVED contribution with an
  open hold (or a positively `failed` attestation) shows `review_state` `held` in `review`,
  `brief` and `work` alike; `next_actor` and `whose_move` are the coordinator's, and only a
  listed operator can release it. A hold on a revision that is NOT approved does not take that
  revision out of review: a revision still awaiting review stays in the reviewers' queue with
  the hold shown beside it, and a revision whose author still has open requested changes reads
  `changes-requested` (the author still owes the changes) with the hold shown too. So
  `work --state held` lists APPROVED-and-held contributions only (kittrial-5bb.272): a held
  revision that is not approved is found under `--state awaiting-review` (or
  `--state changes-requested`) with its hold shown beside it, not under `held`. Every
  refusal driven by the hold - merge-acquire, a `reviewed`/`integrated` fact, the release
  selection, or a release that names the task - says what is wrong AND who can release it.
* **A closed task that is held is not active work** (kittrial-5bb.272, the coordinator's
  resolution at integration, following the closed-queue rule): closing a task whose
  contribution is held removes it from every active work queue, `--state held` included,
  exactly as closure removes review and integration invitations. The hold record stays in
  history and `review TASK` still reports `held`; releasing the hold and the closure are
  separate acts, and reopening the task shows the hold again in the active queue.
* **Approve while held is accepted, and the state stays `held`.** An approval recorded while a
  hold is open does not clear the hold and does not make the contribution integration-ready;
  the effective state stays `held` until a `release-hold` clears it.
* **A hold survives retries and new revisions.** It is not cleared by a new `contribute`, an
  approval, a withdrawal or an exact retry of the hold's own operation id (which reconciles to
  the original record). It names the revision it was audited against for the audit trail, but
  it stays in force across revisions until it is released.
* **Only an explicit release clears it.** `release-hold` names one open hold by its record
  comment id. A release naming a hold that does not exist, or one already released, is
  **refused on the write path** and **ignored on the read path** (`ignored_hold_releases`,
  with a warning), so a stray, duplicated or replayed release can never clear a later hold.
  An operator `void-record` cannot clear a hold: a hold record is part of the surviving
  contribution history, so the void is refused. **A hold is cleared by `release-hold` only.**
* **A stored hold outlives the write switch; the switch governs WRITES only.** Once a hold has
  been written, every reader honours it and every gate refuses integration whatever
  `review_workflow_writes` says: `review`/`brief`/`work` show `held`, and
  `coordination merge-acquire`, the `reviewed`/`integrated` facts, the release selection and a
  release that names the task all refuse. The **way out** is to turn the switch on, record the
  `release-hold` (the release is itself a new-shaped write and is refused while the switch is
  off), then turn it off again if desired, exactly as for the lifecycle void released in
  kittrial-5bb.1013s. With **nothing stored**, nothing differs from main: the merge-slot and
  release gates find no hold and behave as they always did.
* **Both are coordinator actions and both are audited.** They are refused unless the actor is
  a listed operator of this project by the kit's one listed-operator rule (a listed name, or an
  actor of a listed operator's principal); `attest` additionally accepts a listed verifier and
  refuses the contribution's author, the task's assignee, or a party of either. Each record
  carries its actor, time and reason. Contributor-visible holds remain the ordinary
  `request-changes` items. These three operations are **host-only** in this kit: the web route
  refuses `attest`, `hold` and `release-hold` with a sentence, so no web capability is mapped
  to them.

### Staged rollout: writing the new shapes is opt-in

kittrial-5bb.94's coordinator direction is a **two-step ship**, because every shape above is one an older kit fails closed on.

* The **readers in this kit understand every new operation and field unconditionally**: `review`, `brief`, `work` and `history` parse and project `withdraw`, `request-review`, `resolve-item`, `decline-review`, `attest`, `hold`, `release-hold`, an item `severity`, a request-changes `summary` and a bundle task-file `attachment` in both settings below.
* **Writing** them is refused unless the per-installation setting `review_workflow_writes` is on. It is a boolean in the deployment configuration `deployment.private.json` at the runtime root, **absent or false means OFF**, and a value that is not a boolean is **read as OFF with a warning** rather than refused (kittrial-5bb.110 item 2), so a hand-set `"yes"` cannot make `work` and `review` fail for every actor. With it off, `execute` refuses `withdraw`, `resolve-item`, `request-review`, `decline-review`, `attest`, `hold` and `release-hold`, a `request-changes` that carries `summary`, a `request-changes` item that carries `severity`, and a contribution whose delivery carries `attachment`, all **before any native write**. The refusal names the operation or the field at fault (`request-changes summary`, `request-changes item severity`, `operation withdraw`, `contribute delivery attachment`). A legacy `{id, text}` request-changes item or path bundle is an old shape and is still written with the switch off, and an **exact retry** of an operation id already in the chain still reconciles, so a record written while the switch was on stays recoverable after it is turned off.
* **Every flip is audited as a short append-only history** in `review-writes.audit.json` beside the deployment file, under an exclusive deployment lock (kittrial-5bb.110 item 3). Each entry names WHO set it, WHEN and the value it replaced; the history is bounded to the last 20 flips, an `on` (or `off`) that changes nothing appends nothing rather than overwriting the record, and the pre-history single-record form is still read. `review-writes status` returns `audit`, `audit_history` and `audit_agrees`, and **warns when the switch and the last recorded value disagree** - what an older kit (which does not know the file) or a hand edit leaves behind. The audit file is parsed through the same bounded-nesting guard as every other caller-written JSON, so a deeply nested file is a refusal, never a `RecursionError` traceback.
* There is deliberately **no `ORCHESTRA_*` environment fallback**: `deployment.private.json` is the single source, exactly as for `operators` and `verifiers`, and the endpoint supplies the value to the review write path. A contributor cannot set it from a payload.
* The coordinator turns it on once the **rollback target is a kit that reads the new shapes**:

```text
python3 admin.py review-writes status --actor OPERATOR
python3 admin.py review-writes on --actor OPERATOR
python3 admin.py review-writes off --actor OPERATOR
```

The actor must be on the deployment operator allowlist. Until the switch is on, a deployment may roll back to the previous kit safely: no chain it wrote can contain a shape that kit refuses. After it is on, the rollback position is the one described under "Rollback compatibility" below.

Named verdicts extend `approve` and `request-changes` with optional
`next_actor_id` and `due_at`. The SSH and HTTP writers require
`review_workflow_writes` to store either field. Existing records stay readable
with the switch off and exact retries of stored verdicts still reconcile. Review
help advertises the supported field names independently of the installed write
setting.

A kit before named verdicts validates the earlier field set exactly. Before
upgrading an installation that already has `review_workflow_writes` on,
turn it off if that older kit is still the rollback target. Once a named
verdict is written, keep a reader that understands it or reconcile the record
with the operator's void procedure before reverting to an older reader.
Disabling writes preserves stored verdicts.

### Rollback compatibility of the additive operations

`withdraw`, `request-review`, `resolve-item`, `decline-review`, `attest`, `hold` and `release-hold` are new `operation` values in the same reserved `Kind: contribution-review-v1` chain, and `severity`, the request-changes `summary`, the `disposition` fields and a bundle task-file `attachment` are optional additions to existing operations. **Records written before this change keep validating and reading unchanged** in this kit: an item without `severity` reads as `blocking`, a request-changes without `summary` is unchanged, and `note_requests`/`pending_review_requests`/`declined_review_requests`/`withdrawal`/`attestation`/`holds` read empty or null. In the other direction an older kit meets an `operation` it does not know inside a task's chain, fails closed on that chain ("Malformed contribution-review history; operator reconciliation required") and needs an operator void or an upgraded kit - it never silently misreads the record. That is exactly why writing them is behind `review_workflow_writes`: with the switch off (the default) a deployment that may still be rolled back never writes a shape the older kit cannot read, and the coordinator turns it on once the rollback target reads them. The same limits as the `assignee_at_approval` snapshot apply: decide the rollback position before deploying, and use `admin.py void-record` to reconcile a chain an older kit cannot read. After any attachment record exists, rollback below kittrial-5bb.610 breaks that task's whole review history in the same fail-closed way; upgrade every web-service and lane-kit reader before enabling attachment writes.

**Rolling back below the unreadable-hold-chain fix (kittrial-5bb.297) is unsafe while an unreadable chain is a release target.** Kits before that release treat a review chain they cannot parse as unheld - they fail OPEN - so a hold hidden in such a chain does not stop their release selection, their fact writes or their merge slot the way this kit refuses them. Do not roll back past the fix while a task with an unreadable hold chain is a release target in any environment; repair the chain first (an operator void reconciles it, which every kit then reads), or keep the newer kit. An unknown-version chain record - `Kind: contribution-review-v<N>` of a version this kit does not read - can only come from a raw host write and stays flagged until removed on the host: a void cannot target it (the void target must be a record of a version this kit reads), so an operator on the host removes it.

## Target the contribution record, not the latest comment

`contribution` in a `request-changes`, `respond` or `approve` operation names the **contribution record's `comment_id`** — the `contribution.comment_id` returned by `review TASK`, or `contribution_id` on an item returned by `work --mine`. The Git SHA is a separate value: `contribution.commit` in `review TASK`, or `commit` in a work item. The contribution record ID is **not** `latest_comment_id`, which is the newest record in the chain and advances with every reviewer request, response and approval. The two coincide only while the contribution is also the most recent record.

Supplying the wrong id is refused before any native write, and the refusal names the operation, the id you supplied and the id you should have used:

```text
Review operation approve supplied 2, which is the task latest comment id;
reference the current contribution instead (the current contribution id is 1).
Review operation approve supplied not-a-real-id, but the current contribution id is 1.
Review operation approve supplied unknown, but no current contribution has been recorded yet.
```

Read the current ids from `review TASK`. A refusal changes nothing: the review state, the pending items and the comment chain stay exactly as they were, so correct the payload and resubmit with a new operation ID. An **exact** repeat of an already-recorded operation — same operation ID, same canonical payload, same actor — still reconciles to the original comment without writing a second record, including after a later handoff or later reviews.

## Stale `previous`: the refusal returns the current head

Every new operation compares `previous` with the chain's current `latest_comment_id`. A mismatch is refused before any native write, and the refusal carries the current values so the retry does not need a blind extra fetch:

```text
Stale review workflow previous; reread brief. Current latest_comment_id is record-B and review_state is changes-requested; re-read the chain content before deciding.
{"code":"stale-previous","http_status":409,"latest_comment_id":"record-B","review_state":"changes-requested","supplied_previous":"record-A","task":"example-task"}
```

The first line is the human refusal; the second is the same structured error as one canonical JSON line. The CLI prints both on stderr, writes nothing and exits with status 2. `latest_comment_id` is `null` when no review record exists yet, which is the actionable value for the first write. An HTTP transport returns the same JSON object as the `409` detail.

The returned values are an identifier and a state label, not the chain content. Re-read `review TASK` before deciding, then resubmit with a new operation ID and `previous` set to the returned `latest_comment_id`. The field saves one round trip; it never replaces reading.

## Same commit while requested changes are active (kittrial-5bb.556)

When a task's latest delivery has a blocking `request-changes` that has not yet been settled by an un-invalidated `approve`, a `withdraw` (`withdrawn` or `superseded`), or the requester resolving/downgrading every blocking item with `resolve-item`, a new `contribute` naming the same commit SHA (case-folded) is refused before any native write, even if `base_commit`, `delivery`, `repository` or `summary` differs.

While any blocking item of that delivery's reviews is still open, the refusal sentence is:

```text
this commit was already reviewed and changes were requested; answer the review with respond, or deliver a new commit (review <id>)
```

Once every blocking item has been answered with `respond` (so the delivery awaits re-review and is not yet settled), the refusal sentence is:

```text
this commit was already reviewed and its requested changes were answered; wait for the reviewer to review it again, or deliver a new commit (review <id>)
```

- **CLI / SSH endpoint**: prints `ValueError: <sentence>` on stderr, writes nothing and exits with status `2`. The structured exception (`SameCommitChangesRequested`) carries `detail` with `code` `"same-commit-changes-requested"`, `http_status` `409`, `task`, `review_id`, `commit` and `answered`, and the endpoint envelope adds `review_status: 409`, `review_id: "<id>"` and `review_answered` (`false` or `true`).
- **HTTP (`POST /v1/projects/{id}/tasks/{task}/reviews`)**: returns HTTP status `409` (`error.code` `"conflict"`) with `error.message` set to the same sentence and `error.detail` `{"review_id": "<id>"}` on both the endpoint and disposable in-process backends, writing nothing.
- **Exact retries**: an exact `operation_id` retry of the original `contribute` (with a new or omitted `Idempotency-Key`) still reconciles (`201`, `reconciled: true`) instead of hitting this `409`; a repeat with the same `Idempotency-Key` replays the stored first `201` answer (`reconciled: false` on the endpoint backend, no `reconciled` key in-process) without duplicating the contribution.

## Discover current work

```sh
b work --mine
b work --state changes-requested
b work --state awaiting-review
b work --state awaiting-integration
b work --state held
b work --state reconciliation-needed
b work --claimable
b brief example-task
b review example-task
```

`--state` filters on the review state the row shows BEFORE a malformed handoff journal turns that shown state into `error`, so a row is always found under the review state it displays apart from that override — including a follow-on contribution whose recorded evidence lags it. Two additive values: `--state reconciliation-needed` selects the rows whose recorded evidence must be reconciled first, whatever review state they show, and `--state error` additionally finds the rows the journal override turned into a shown `error`; neither clears anything. `--claimable` lists only the rows the one bounded claimability rule marks claimable.

The queue sorts requested changes first and shows task status, owner, review state, exact contribution commit and separate lifecycle values/scope. `--owner ACTOR`, `--limit` and `--offset` support coordinator scans. Pages are fresh views, not immutable history snapshots. Closing a task removes its review and integration invitations (see "Withdrawing or superseding a contribution"); outstanding requested changes and malformed review history stay visible. Closure is still not acceptance. Check the scope-match field before applying historical lifecycle evidence to the current contribution.

`review TASK`, `brief` and `work` combine the workflow chain and lifecycle evidence in **one shared projection**, so they cannot disagree about whether a contribution is integrated. The review write receipt (`review TASK --file payload.json`) reports the same effective `review_state` as those reads, plus the same additive `workflow_state` and `integration` fields, so an approval whose scoped integration evidence was recorded earlier is receipted as `integrated` rather than `awaiting-integration`. Additive fields:

- `review_state` is the effective state and may now be `integrated`, `held` (an open integration hold or a positively failed verification), or `withdrawn`/`superseded` after a `withdraw` operation.
- `workflow_state` is the raw append-only workflow state, kept clearly separate (`none`, `awaiting-review`, `changes-requested`, `awaiting-integration`, `held`, `withdrawn`, `superseded`, or `legacy-review-ready` for the legacy label).
- `integration` reports `fact`, `scope`, `scope_token`, `source_commit`, `integration_commit`, `matches_contribution`, `newest_fact`, `newest_scope_token`, `newest_scope`, `reverted`, `reverted_commits` (bounded) and `reverted_total` for the current contribution. Each `prior_contributions` entry carries the same block for its own FULL commit, so a follow-on read also answers whether the replaced revision is integrated. A top-level `integration_disagreements` list (and, in `brief`/`work`, a matching human-readable warning) names both facts and both scopes whenever `newest_fact` differs from `fact`, and carries a `reverted` entry naming the removed commit(s) whenever a host-issued revert applies to the contribution.
- `next_actor` is the next-action actor as a caller-neutral ROLE (`assignee`, `reviewer`, `coordinator`, `operator`, `anyone`, `none`, `unknown`) from the same decision that gives `work`'s `whose_move`: `whose_move` is the caller-relative answer, `next_actor` is that decision's role, and both say `unknown` where the decision cannot be told (a withdrawn or superseded final revision with no open item). Open `integrated` work is the COORDINATOR's role and move - the coordinator closes the task or records what remains, and it is never read as the assignee's call (kittrial-5bb.336). It is never null: a malformed chain or row reads `operator`. It is deliberately separate from the assignee and never a person.
- `work_state` is the review state shown, or `reconciliation-needed` when the shared projection found recorded evidence that must be reconciled first; `reconciliation_needed` is true exactly for those rows and `reconciliation_reasons` names the facts (`integration-facts-disagree`, with both scopes and both values; or `lifecycle-scope-lags`, naming the current contribution's commit and the prior commit the newest recorded scope names). Both are selection signals: they never replace `review_state`, never clear an item or blocker, and infer neither abandonment nor deployment. The `Reconciliation needed: ...` line is added to the EXISTING `warnings`/`integration_warnings`, not to a new field.
- `claimable` is the bounded claimability answer (see FINDING_WORK.md) when the read states it, and every `work` row carries it.

What the review read does NOT do, stated rather than implied: reconciliation is raised only by the two evidence-backed signals above, so **a checkpoint's prose or `source_commit` that contradicts the evidence is not detected**, and **a scope naming a 7-character commit, or a different full commit sharing seven characters, reads its normal state with no reconciliation prompt**. Only a scope naming a PRIOR revision of the current contribution raises `lifecycle-scope-lags`. `claimable` does not consider open dependencies or parent tasks, and a re-contribution of the SAME commit reads `integrated` after its own approval.

Exactly what each match field means:

- `lifecycle` and `lifecycle_scope` are the **newest recorded scope** only. They are a newest-wins historical view; they are not scoped to the current contribution.
- `lifecycle_matches_contribution` (top level, `brief`/`work`) keeps its **original meaning**: it is True only when the scope currently shown in `lifecycle`/`lifecycle_scope` — the newest recorded scope — belongs to the current contribution's FULL commit. It becomes False as soon as a later scope for other work is recorded. Check this field before applying the top-level `lifecycle` values to the current contribution.
- `integration.matches_contribution` is the additive **ANY-scope** answer: it is True when any recorded scope names the current contribution's FULL commit, regardless of scope order.

An approved contribution displays `integrated` when **any** lifecycle scope whose `source_commit` equals the contribution's FULL commit records `integrated=passed`; scope order does not matter, so recording a later release/live-verified scope does not return settled work to the awaiting-integration queue. That rule is deliberately **any-pass-wins**, and the owner decision on kittrial-5bb.32 (comment 01a0eea4-46e8-7c3e-8878-90914d5adcd8) is to **keep it**: an older pass for the same commit is not undone by a newer `integrated=failed` recorded under a different scope, and `integration.newest_fact` reports the newest matching value so the rule is auditable rather than accidental. The decision to keep the rule is paired with two explicit mechanisms instead of a silent newest-wins change: the disagreement between `newest_fact` and `fact` is **warned about** on every read, naming both facts and both scopes (`integration_disagreements`, `warnings`), and removing an integrated commit is an explicit **audited revert record** rather than a newer failure — see "Reverting integrated work" above. The rule also decides an additive follow-on's accepted `base_commit`: since the reported scope is the **newest passing** scope, an older passing scope's `integration_commit` is refused once a newer scope passes for the same commit, while an earlier pass is still accepted after a later failure recorded under another scope (unless that exact integration commit was reverted). `integration.scope` is deterministic — the newest scope that records a trusted pass, otherwise the newest matching scope, with ties broken on the scope token — and a scope token recorded more than once keeps its newest recording position. A newest manual (unstructured) assertion, ordering ambiguity, or a value/label disagreement — including a tampered `lifecycle-scope` label — leaves the integration fact unknown instead of reusing an older pass, and `project_facts` and `integration` apply the same trust rule to the same events. A reverted integration commit reports `fact` `reverted` with `reverted` true. All of these fields are additive to the previous JSON.

`brief` prioritizes pending review actions over an older checkpoint's next action. It shows up to five pending items with a pointer to `review TASK` for the rest. Generated CURRENT.md includes a bounded review queue; native `list` remains unchanged. Legacy `review-ready` labels remain discoverable, but structured review state takes precedence. If a task has no checkpoint, its description and acceptance are shown without calling it legacy work.

The structured protocol is an append-only native comment chain with previous-comment checks. Do not hand-edit those comments. Forked/malformed records fail clearly and need operator reconciliation. Report/label changes are separate writes; a retry repairs interrupted removal of review-ready, while structured state stays authoritative.

For example, if review returns contribution.comment_id = record-A, contribution.commit = <Git SHA>, and latest_comment_id = record-B, submit contribution = record-A and previous = record-B. Do not put the Git SHA in either comment-ID field.

Handoff acceptance binds the complete disposition (including kind and supersedes) before transfer. The `.handoff-recoveries` journal is included in coordination backups and validated on restore. Interrupted completion keeps the original disposition ID on the accepted request. Older incomplete recovery identities fail closed and require explicit operator reconciliation; they are not silently promoted to exact retry evidence.


## An integrated contribution on a task that stays open

An integrated contribution does not close the task. On an integrated-but-open task
the work and lane views name the COORDINATOR as the next actor: the coordinator
closes the task, or records the remaining scope as a hand-back (`coordinator
followon` or `admin.py followon`), which makes it the assignee's move and shows its
text there. Deployment or verification may still be the coordinator's move;
integration alone does not require the assignee to invent more implementation work.
A closed task remains history, and an unassigned integrated task does not invent a
holder. A newer coordinator comment on an open assigned task requires the assignee to read and acknowledge it; a recorded hand-back separately holds the implementation move until resolved.


## The merge gate: the slot only for the approved head (kittrial-5bb.750)

A `merge-acquire` that names a `head` is judged on the review chain, under the project lock, before any slot or context read. The slot is taken only under all of these conditions:

- the exact task row exists;
- the chain is readable and unheld;
- the task is open;
- the current contribution's validated approval names exactly that head;
- with `independent_approval` on, that approval is independent.

The same decision runs on every replay, so a stale success is never returned for a world that now refuses. A project can require a head with `premerge_requires_head` (`admin.py merge-gate` on the host, or `POST /v1/projects/{pid}/merge-gate` from a project administrator's own session; see [the operational workflow](OPERATIONAL_WORKFLOW.md#acquire-for-the-approved-head-kittrial-5bb750)).

**A headless acquire with the setting off keeps base's behaviour.** A hold or an unreadable chain still refuses, as do `independent_approval` and `coordinator_writes` when they are on. Closure and approval are not judged, so an unheld closed task can take the slot, and so can an unapproved one when `independent_approval` is off. A project closes that gap by turning the setting on.

**The kit cannot stop a forge merge that never asks it.** The single-task reads carry a `merge_gate` block computed by the same function as the gate: `review TASK` always, and the `brief` and the HTTP brief only when the block approves a head (the brief's size is bounded, so a refusing block is left out; its absence means it cannot approve). `client.py premerge TASK --head COMMIT` exits 0 only when that block approves exactly that head. Run it in the forge's CI job, or by hand before pressing merge. Any other HTTP consumer must fail closed in the same way. A missing, null or non-object block does not approve, and neither does a block with no `refusal` member, a non-null `refusal`, or an `approved_head` other than the head being merged (see [the CLI contract](CLI_CONTRACT.md#the-merge_gate-block-and-premerge-kittrial-5bb750)).

## Review standards and accountable sign-off (Phase 1)

Projects can adopt an explicit, versioned **review standards register** (`.standards/head.json` + append-only `.standards/versions/v<N>.json`).

### Zero-impact rule when a project has no register
- A project has **no register** when it has neither `head.json` nor any `versions/` entry (`drafts/`, `gate.json`, `commits/`, and `waivers/` created before version 1 are ignored for this test).
- While a project has no register, `brief`, `work`, `review`, `approve`, and `GET /v1/projects/{pid}` behave identically to a project without review standards: no extra keys are added to `brief`/`work`/`review`/`project`, no check records are required, nothing is refused, and no sign-off is written or fetched.
- Once `head.json` or any `versions/` entry exists, an unreadable or invalid register (or a symlinked/non-directory `.standards`) is classified as **damaged**: `warn` mode records `damaged_register: <detail>` in `would_have_refused` without refusing approval, while `block` mode (or a damaged `gate.json`) refuses approval until `.standards/` is repaired or restored. `GET /v1/projects/{pid}` includes a `standards_gate` object whenever a register exists or `.standards/` is damaged/unreadable: if `.standards/` cannot be searched, `GET /v1/projects/{pid}` still answers HTTP `200` with `standards_gate.mode: "unavailable"` and a path-free reason class, whereas a damaged or unreadable `gate.json` shows `mode: "block"`, `source: "damaged"`.
- **Store and OS error redaction:** Standards store warnings, damage details, and refusals use `.standards`-relative labels and path-free reason classes (never host filesystem paths). When `endpoint.py` catches an escaping `OSError`, it marks the reply with `fault: "os-error"`; `EndpointBackend._checked` logs the raw stderr line to the operator log (`os-error: the endpoint answered with an OS error for <action>: ...`) and returns only a path-free `'filesystem error'` (or `'filesystem error: <reason class>'`) detail to HTTP clients. (This mark fires only on escaping `OSError` instances, not on an `OSError`'s text re-raised inside another exception class such as `ValueError`.)

### Register versions, shared inheritance, ownership, and drafts (R1–R3, R5, R12)
- Every register change writes an immutable `v<N>.json` snapshot; historical versions remain readable via `standards show --version <N>` and `GET /v1/projects/{pid}/standards?version=<N>`.
- A project marked `"shared": true` can be inherited one level deep (`"inherits": "<shared_pid>"`). Inherited `must` rules are read-only in child projects: a child cannot re-declare, weaken, narrow, or drop an inherited `must` rule, nor clear or switch `inherits` (`PUT` with `inherits: null` or another parent) while a live shared parent register defines any `must` rule (if a shared parent project no longer exists, the child can detach `inherits` to recover). Inherited `should` rules may be promoted to `must` or refined locally.
- Every rule has a **person** `owner` (never an agent or worker credential); new rules without an explicit severity default to `should`, and `standards lint` warns when `all_changes` `must` rules exceed `all_changes_must_limit` (default `5`) or cite unknown `ref` keys.
- A rule's active person owner (including a project `viewer` who owns the rule) can update their own rule directly (`PATCH /v1/projects/{pid}/standards/rules/{rid}` or `admin.py standards rule-edit`), which notifies project coordinators via an unthrottled project-local coordinator member note over HTTP (`notified_coordinator: true` iff the coordinator note was written) and appends to `.standards/notifications.jsonl` on the host. Every `PUT /v1/projects/{pid}/standards` (including creating an empty `v1` register) requires a coordinator, project owner, or `named_editors` person. If a rule owner departs (`admin.py standards owner-departed`), edit and waiver authority falls back to project coordinators until reassigned.
- Agents and contributors cannot edit rules directly; they submit rule drafts (`standards draft-propose` / `POST /v1/projects/{pid}/standards/drafts`) for a person rule owner or coordinator to accept or reject (`POST /v1/projects/{pid}/standards/drafts/{did}/decision` or `admin.py standards draft-decide`).
- **Host `admin.py` trust boundary:** Like `admin.py requirement-apply` and `admin.py delegation-record`, `admin.py standards ...` trusts the host shell (`require_configured_operator` verifies and records `--actor`). Anyone able to run `admin.py` as the kit user on the coordination host is treated as a person-operator (including a host coordinator acting under the owner's delegation). **Agent worker lanes must never run as the kit user on the coordination host**; they connect only via the confined SSH `endpoint.py` or HTTP credentials, both of which refuse person-only standards writes unconditionally.

### Applicability, check records, citations, and verifier CI observations (R4, R6, R9, R15)
- **Trusted diff sources, append-only observations, and per-part provenance:** Changed paths for `paths` and `languages` rules come **only** from `serving_repos.<pid>` (`git merge-base <target_ref_sha> <commit>` against `<commit>` with `--no-renames`) or an independent verifier commit observation (`commits/<commit>.json`). Author-supplied `contribution.base_commit` is **never** used to compute `changed_files`. `commits/<commit>.json` preserves an append-only `observations` list: ordinary observations are capped at `32` entries and `512 KiB` per recorder party and `256` entries and `4 MiB` total per commit (refusing `409` past a cap and never evicting existing entries), while each party also has a separate `8`-entry compact fail-only allowance (`<= 16 KiB` per entry, `256` reserve entries total across parties, failing CI items only and no file lists, within an `8 MiB` file ceiling) outside the ordinary count and byte caps so a recorded `fail` is never kept out for lack of room. When an ordinary observation carrying failing `ci_checks` alongside `changed_files`, `tree_files`, or passing `ci_checks` hits an ordinary cap, the failing `ci_checks` items are stored in the compact fail-only reserve (subject to the reserve's own limits) and the response reports `stored_in_fail_reserve: true` with `stored` and `dropped` (`changed_files`, `tree_files`, `passing_ci_checks`). Once ordinary slots or bytes on a commit are full, later passes or file lists cannot be recorded unless a single-delivery waiver is granted or an operator archives `.standards/commits/<commit>.json` and re-records any still-active CI `fail` entries before replacing it. Every part retains recorder provenance (`changed_files_recorded_by`, `tree_files_recorders`, and per-item `ci_checks[].recorded_by`). At recording time, any recorder same-party with an existing commit author, current task assignee (via `task_id` or checkpoint commit), reviewer, or approver is refused; at evaluation time (`approve`, `request-changes`, `recommend`, `brief`), observation parts from a participant's party that could help pass (`changed_files`, `tree_files`, and passing CI items) are excluded (`unverified` / `diff_unverified`), whereas recorded CI `fail` results always count with their recorder regardless of party.
- **Reviewer `not_applicable` tally under `diff_unverified`:** When diff status is `diff_unverified`, path- and language-scoped `must` rules require a check record or waiver in `block` mode; if a reviewer marks such a rule `not_applicable` with a reason, that check **counts toward the reviewer's `must` `not_applicable` tally** derived from committed sign-offs. Configure `serving_repos.<pid>` or record commit observations (`standards inspect-commit` + `standards record-commit`) when automatic path/language filtering without `not_applicable` entries is desired.
- Judgement `pass` check records supply either server-validated `file:line` citations (`1 <= start <= end <= line_count` against regular text blobs `<= 10 MiB` in `<commit>`'s tree — validated directly against the self-contained verified bundle, `serving_repo`, or verifier `tree_files`) or `{ "kind": "command", "command": "...", "exit_code": 0 }`. Pre-lock git inspection on review and approval paths waits up to `15 s` to acquire the installation-wide bundle fetch lock (`lock_timed_out` when the lock stays busy), after which the inspection itself is bounded to `8 s` (killing the `git` process group on POSIX via `os.killpg` and the process tree on Windows via `taskkill /F /T /PID` on timeout so child helpers such as `git index-pack` cannot outlive the request): if git inspection times out (`inspect_timed_out` or `lock_timed_out`) before `<commit>`'s tree is available and no verifier `tree_files` exist, a `file:line` citation check returns transient `503` (record a verifier commit observation via `standards inspect-commit` + `standards record-commit` if a bundle exceeds the `8 s` unbundle budget), whereas approval diff evaluation falls back to `diff_unverified` and records `git_inspection_timed_out: true` on the sign-off (`warn` mode never refuses and lists unresolved `must` rules in `would_have_refused`; `block` mode accepts a non-citation check record or waiver). `not_applicable` requires a non-empty `reason`; `fail` requires `{ "kind": "review_item", "item_id": "<id>" }` naming a review or recommendation item on the contribution.
- Reviewers cannot assert `pass` on a `mechanical` rule, and cannot mark a `mechanical` `must` rule `not_applicable` when a `fail` CI result is recorded for that commit (a single-delivery waiver is required instead); mechanical sign-off rows always retain `ci_evidence` alongside any reviewer check or waiver.
- **Dedicated `verify` credential:** Project owners and coordinators can issue a standalone `verify`-scoped credential (`POST /v1/projects/{pid}/worker-credentials` with `scopes: ["verify"]`). It receives only `CAP_STANDARDS_VERIFY` (never `CAP_READ` and never grants), is accepted only on `POST /v1/projects/{pid}/standards/commits/{commit}`, and carries its issuing person's party (`credential['user_id']`).
- Reviews (`request-changes`, `recommend`, `approve`) may also declare `declared_tool` and `declared_model` (R9), and an approver may pass `"adopt_recommendation": "<comment_id>"` to adopt check records from a standing independent recommendation on the same contribution and commit while keeping sign-off accountability on the approver.

### Gate modes, single-delivery waivers, and context-pinned sign-offs (R7, R8, R8a, R10)
- **Per-project `warn` / `block` gate on every approval:** Defaults to `warn`. Switched only by a person coordinator/owner (`PUT /v1/projects/{pid}/standards/gate` or `admin.py standards set-gate`). Every new `approve` native would write — including on closed tasks or a subsequent approval of an already-approved delivery — is evaluated against the gate. In `warn` mode, unresolved `must` rules never refuse approval and are listed in `would_have_refused`; in `block` mode, any applicable `must` rule without a passing check or active waiver refuses approval.
- **Single-delivery waivers:** Granted only by a person session (rule owner or coordinator/owner, strictly outside the delivery author's and task assignee's party) via `POST /v1/projects/{pid}/tasks/{tid}/waivers` or `admin.py standards waive`. Every waiver binds `(task_id, contribution_id, commit)` (`this-delivery`, optionally bounded by `--until YYYY-MM-DD` UTC) and **dies immediately** if a new contribution changes `contribution_id` or `commit`. If `.standards/waivers/` cannot be read (`0o300`/`0o600` or damaged), `GET /v1/projects/{pid}/tasks/{tid}/waivers`, `brief`, and `block`-mode approvals answer transient `503` (path-free reason class, retryable), whereas `warn`-mode approvals still land (including for coordinator agents and with `approval_by_another_party` enabled) and record `unreadable_waivers: <reason>` in `would_have_refused`.
- **Context-pinned sign-offs:** Every approval in a project with a register pins the contribution's register version (`pins/<contribution_id>.json`) and writes an append-only durable sign-off keyed by `(contribution_id, operation_id)` (`signoffs/<contribution_id>.committed.<operation_id>.json`, or `<prefix>.committed._sha256-<digest>.json` when either id contains `.` or exceeds inline filename length; staged before the native `approve` comment and crash-recovered by `operation_id`), preserving every approver's sign-off and `must` `not_applicable` tally and returning each approval's own sign-off on exact retry. The latest sign-off (with `earlier_sign_offs` listing prior approvals on the same delivery) is rendered rule-by-rule (with results, evidence, and waivers) on the task page, `GET /v1/projects/{pid}/tasks/{tid}/sign-off`, `GET /v1/projects/{pid}/tasks/{tid}/sign-off.md`, and `standards sign-off <TASK> [--format text|json|markdown]`. Sign-offs always state **"Checked against standards register v\<N\>"** (never "certified" or "guaranteed") and note if a newer register version has been published since the contribution was pinned.



## Review-head CI gate (`kittrial-5bb.680`)

Verdicts (`approve` and `request-changes`) accept an optional client-attested `ci` object (`{run_id, head_sha, workflow, url, jobs}`) recording the CI run for the delivered contribution head.

### Trust model (Option a — client-attested)
- The coordination server holds no GitHub credentials and makes no outbound network calls.
- When `ci` is supplied, the server mechanically validates its shape, exact `head_sha == contribution.commit`, repository/workflow binding, and required-job conclusions.
- **Limit:** A dishonest authorized approver can fabricate a syntactically valid `ci` object; detecting fabrication requires checking the `run_id` externally (e.g. `gh run view <run_id>`). Every reader (`review_workflow.projection`, `briefing.brief`, `briefing.format_brief`, `web_lifecycle.integration_check`) labels stored `ci` explicitly as **`client-attested CI (unverified by server)`** (`attested: "client"`).

### Per-project configuration (CLI-only, operator allowlist)
- Configured per project in `<project>/.ci-gate.json` via `admin.py ci-gate`:
  - `python3 admin.py --root /PATH/runtime ci-gate PROJECT show`
  - `python3 admin.py --root /PATH/runtime ci-gate PROJECT history`
  - `python3 admin.py --root /PATH/runtime ci-gate PROJECT set --mode required --repository OWNER/REPO --workflow Tests --required-job "..." --actor OPERATOR`
  - `python3 admin.py --root /PATH/runtime ci-gate PROJECT set --mode off --actor OPERATOR`
  - `python3 admin.py --root /PATH/runtime ci-gate PROJECT resolve-pending --actor OPERATOR [--discard --reason "..."]`
  - `python3 admin.py --root /PATH/runtime ci-gate migrate-audit`
- Absent `.ci-gate.json` defaults to `mode: "off"`. Damaged, symlinked, oversized (`>16 KiB`), duplicate-key, unknown-key, or empty-`required_jobs` configs **fail closed** and refuse `approve`.
- **Locking, audit, and host recovery:** All admin writers that hold both locks (`ci-gate`, `lifecycle` correction/abandonment, `adopt-actor`, `followon`, `fault-clear`, `delegation-record`, `decision-attest`, `decision-change`) and endpoint interface checks (`endpoint.py`) acquire the project's `.coordination.lock` **first** and the deployment lock (`deployment_config_lock` / `review_writes_lock`) **second** — ONE canonical lock order across all writers so no two commands invert against each other. Operator transitions are stored in `<runtime>/ci-gate.audit.json` (bounded at 200 entries and 2 MiB, reserving room for both the Phase-3a finalizing marker and the newly committed entry before publishing `.ci-gate.json`, with per-project pending slots for crash recovery, two-step durable finalization plus per-project `reconciled` retry receipts preserving retry identity across directory sync failures and intervening sets on other projects, and automatic idempotent migration from legacy `deployment.private.json` `ci_gate_audit` and `ci_gate_audit_damaged_*` keys from every `ci-gate` entry point). A set on project A never blocks on an unresolvable/retired/unreadable foreign pending slot B or foreign directory-metadata error (it keeps B pending, warns on stderr, and proceeds on A); operators resolve or discard a stale slot explicitly via `admin.py ci-gate PROJECT resolve-pending --actor OPERATOR [--discard --reason "..."]`, which refuses `--discard` unless staleness is confirmed (unapplied policy, confirmed policy corruption, or retired project — never on transient I/O errors or unretired missing directories) and durably records the acting operator separately (`resolved_by`/`resolved_at`/`resolution` on manual commit/finalize, and `actor`/`proposed_mode`/`reason` on discard). Transient audit read I/O errors leave `ci-gate.audit.json` untouched and fail retryably; only confirmed corruption is moved aside as `ci-gate.audit.json.damaged-<stamp>`. Per-project `.ci-gate.json` and `<runtime>/ci-gate.audit.json` are host-level configuration/audit files and are not included in project coordination backups (`backup-copy` / `restore-new`); back up and restore them with host runtime configuration, and re-apply `admin.py ci-gate PROJECT set` on a replacement host before resuming approvals.
- `admin.py ci-gate PROJECT set --mode required` **refuses** (does not merely warn) if `review_workflow_writes` is OFF.
- `ci` remains **optional on `request-changes`** so broken or unsafe deliveries can be rejected immediately without waiting for CI.
- **In-process backend (`http_service.py --backend inprocess`):** Intended only for disposable local validation; as constructed by `http_service.py` / `build_backend`, it **does not enforce** `.ci-gate.json` (in-process projects have no host project directory). Production deployments must use `--backend endpoint`.
- **CLI vs HTTP `ci: null` contract (approved legacy exception):** Raw CLI attachments (`client.py review --file` / `review_workflow.check_write_fields`) refuse an explicit `"ci": null` in **both** `off` and `required` modes (`approve/request-changes ci must be an object or absent, not null`). Over HTTP (`POST /v1/projects/{pid}/tasks/{tid}/reviews`), null optional fields are stripped before dispatch, so `ci: null` acts as absent (allowed on `approve` in `off` mode, refused as missing `ci` on `approve` in `required` mode, and allowed on `request-changes` in both `off` and `required` modes because `ci` is optional on `request-changes`).

### Rollback boundary and runbook
- **One-way kit floor:** `review-writes on` (any gate mode) followed by one ci-bearing write sets the one-way kit floor at `.680+` for every task holding an unvoided `ci`-bearing record (pre-`.680` `validate()` rejects unknown field `ci` and fails replay as `Malformed contribution-review history`).
- **Preferred rollback (keep `.680+` binaries):**
  1. `python3 admin.py --root /PATH/runtime ci-gate PROJECT set --mode off --actor OPERATOR`
  2. `python3 admin.py --root /PATH/runtime review-writes off --actor OPERATOR`
  Existing `ci`-bearing records continue replaying cleanly because `review_workflow_writes` is a write switch, not a read limit.
- **Emergency downgrade below `.680` (exact order required — ONE-WAY):**
  On a `.680+` kit, `admin.py void-record` **refuses** to void a still-valid `ci`-bearing record (`effective()` keeps it, `protected()` lists it, and `check_void()` raises). The `Malformed` error's pointer to `void-record` works **only on the pre-`.680` binary**. If downgrading binaries below `.680` is unavoidable:
  1. Downgrade to the pre-`.680` binary first;
  2. Void each affected `ci`-bearing comment (and any downstream review-chain comments whose `previous` references it) with the pre-`.680` `admin.py void-record`;
  3. Replay.
  - **One-way warning:** For any task whose voided `ci`-bearing record `.680` still links into the chain, this emergency runbook is **one-way**. Upgrading back to `.680` later re-evaluates `check_void()` on every read and **restores every voided `ci`-bearing record** that `.680` still links (emitting `"Operator void record(s) refused and ignored ..."`), while `.680`'s `void-record` refuses to re-void it. An operator who uses the emergency downgrade must either **stay on the old binary** or **let a new review record written on the old binary fork the chain first** (which un-protects the old record so its void stays applied) before upgrading back to `.680`. Note two consequences of this emergency path: (1) any forking record written on the old binary is **never gated** by `.ci-gate.json` (so an `approve` written on the old binary stands after upgrading back without `ci` even if the gate is `required`), and (2) any **downstream non-`ci` responses** (such as a `respond` answering a voided `ci`-bearing `request-changes`) **stay voided while the `ci`-bearing record they answered returns** on upgrade back.
