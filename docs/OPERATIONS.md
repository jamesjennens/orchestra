# Installation and recovery

## Lifecycle event audit and host corrections

`admin.py --root ROOT lifecycle-audit PROJECT --limit 50 --offset 0` is a read-only,
bounded page of recorded lifecycle attribution and standing approval evidence.
It reports omitted and unclassifiable counts, project-wide questionable fact
counts, and every correction's operation key, operator, native time, reason and
evidence. Active VOID, retracted VOID, retraction and incomplete native comments
remain visible. `correction_status` says incomplete or damaged; an unpaired
native comment never establishes issuance authority or silently reads as a
clean audit. Event and correction pages share `--limit` and `--offset`;
`page_total` and `next_offset` cover both streams, and their omitted counts are
reported separately. A recorder's current assignee or
operator relationship is shown separately from approval at recording time;
historical principal ownership cannot be proved by today's registry. Questionable
evidence is for operator review, not a finding of fraud. Reads create no store.

### D2 audit and release diagnostics

Keep audit reports and their frozen native/protected evidence on the host, outside
the source repository. The report is untrusted, advisory data for operator review.
It records no correction, lifecycle fact, assignment or approval.

A complete kit retry pair appears in `kit_intermediates`: the exact retry reason,
same task/dimension/author, consecutive unique native child orders and a canonical
following payload are required. Existing previous-value evidence must agree.
Second-resolution timestamps may be equal when those native child IDs prove the
order; missing/duplicate orders and reversed or unusable times stay unknown.
Only the intermediate leaves revised questionable/unclassifiable totals. The
following fact retains its own recorder, approval and correction assessment.
Unpaired retry candidates remain explicit unknown evidence. Ordinary non-lifecycle
native events have a separate stream. `original_counts` preserves the old audit's
raw-row counts; revised totals and overlapping reason/cause counts deduplicate
native event IDs. Raw page items can repeat an ambiguous native ID: reconcile
revised totals using ID unions, rather than adding overlapping categories or pages.

Only this host audit adapter reads native version history. It uses read-only
`bd history ID --json --limit N` for parent tasks and their lifecycle event IDs.
The history enrichment budget is 24 native calls, 128 versions per issue plus one
truncation sentinel, 1,024 returned versions across the audit, 1 MiB stdout per
call, 4 MiB charged stdout across the audit, and ten seconds across history reads;
each call receives at most three seconds or the remaining deadline. The existing
bounded native runner stops overlarge output and times out the native process;
its bounded pipe/cleanup overhead is additional. The existing export and audit
analysis are outside this history-read deadline. `historical_read_coverage`
reports the limits, calls, returned versions, received/charged bytes, elapsed time,
unread ID count and stop reason. A failed byte-cap read is charged its byte allowance.

A native version proves the assignee field at that commit. The audit joins the
parent's exact commit to the lifecycle event's first native creation commit,
checks both current heads and unchanged event bytes, and reports that commit as
its basis. It never interpolates a holder between versions. Missing/truncated,
damaged, tied, mismatched or gapped history remains `unknown`; a backdated/imported
creation outside native one-second timestamp rounding is unproved. Today's holder
stays separate. The committer is the service identity, never who assigned.
`assigned_by` additionally needs a unique validated assignment notice connected
to the actual native holder and a matching native holder transition with strict
time ordering. Even that is attributed evidence, not authenticated historical
principal ownership. An exported JSON field cannot supply host history context.

Every event, correction, pair, unpaired retry, ordinary/unknown native row and
unreadable-chain stream shares `limit`/`offset`; follow `next_offset` until null.
Each stream reports totals and omissions. Retain the snapshot and all pages with
their history coverage. A cap is unknown evidence, not an empty clean category;
concurrent native edits can cause a head mismatch and require a fresh audit.

Release selection, query and CLI dry-run reports can include bounded
`review_void_diagnostics` for an individually validated, currently ineligible
review VOID that changes the hold result, including a failed attestation or repair
fork as well as a hold/release. They name exact task/target/VOID IDs, the target
operation, nullable hold/release IDs, issuer,
current result/reason and an explanatory counterfactual. At most 50 are shown,
with total/omitted counts. The host release-query adapters reuse the existing
runtime authority-audit reader, capped at 256 KiB and 200 entries, to supply typed
optional evidence. Only a retained baseline/ordered trail that agrees with the
current list and covers the VOID time proves prior eligibility. A proved prior
operator absent now gets `currently-ineligible-review-void`; a proved ineligible
issuer at that point is omitted, without claiming lifetime history. Missing,
unreadable, damaged, symlinked, capped, mismatched or temporally ambiguous evidence
instead yields `review-void-eligibility-unknown` and explicit unknown eligibility.
Local reads without that context also stay unknown; payload claims and today's
list never prove past membership. No audit file is created by the read.
A canonical review VOID repairs malformed/forked history; it cannot remove a
protected linked hold. Removing its issuer can therefore make the current chain
unreadable: that result remains unreadable and the existing release refusal
still applies. A counterfactual is never used for target selection, reverts,
attestations, gates or writes. Irrelevant, damaged or protected VOIDs do not gain
this diagnostic. These paths never load native assignment history.
The web release-query route returns these issuer identities and reasons only to
callers with the project's coordinator capability. Diagnostics add review
projection and counterfactual computation to the existing read; R1 reviewer fixtures
showed roughly twice the reader cost. Tasks with no potentially inactive VOID
comment now skip the extra projections; candidate tasks still pay that cost.
The output cap is not a candidate-processing
cap. Computing them only on request would require a separately agreed request
flag; this revision preserves the current additive route response.

### Host corrections

The host-only writer is OFF on a new installation and stays OFF on upgrade unless
an operator explicitly changes it. First install this reader, backup and restore
support on **every installation that may hold or restore the project**. Then a
listed deployment operator may use. The switch takes a **plain listed name
only**; a project principal's bound actor may issue VOID/retraction, but cannot
flip this installation setting merely by its principal binding:

```sh
python3 admin.py --root ROOT lifecycle_void_writes status --actor OPERATOR
python3 admin.py --root ROOT lifecycle_void_writes on --actor OPERATOR
python3 admin.py --root ROOT lifecycle-event-void PROJECT EVENT_ID --actor OPERATOR --reason "Evidence is incorrect" --evidence REVIEW_POINTER --operation-id UNIQUE_KEY
python3 admin.py --root ROOT lifecycle-event-retract PROJECT UNIQUE_KEY --actor CURRENT_OPERATOR --reason "Evidence reconciled" --evidence RECONCILIATION_POINTER --operation-id NEW_UNIQUE_KEY
python3 admin.py --root ROOT lifecycle_void_writes off --actor OPERATOR
```

Use a fresh unpredictable operation key, or omit `--operation-id` to allocate one.
Retain the returned key and exact reason/evidence/actor for retry. A failure after
the native comment write says the effect is uncertain and names that key. The
exact retry binds the already stored native comment and publishes its missing
host record; it does not create another native comment. A reused key naming
different content or actor refuses. Retraction names the VOID operation key.
If another key already voids the event, a pending/cut key cannot publish a second
VOID on retry: the refusal names the operation already in effect.

**An incomplete correction stops this project's backups** until the native comment
is either paired with a valid host entry or abandoned. Losing the original command
does not lose its words: `lifecycle-audit PROJECT` lists the incomplete operation,
actor, reason and evidence. Read the task's native comments (`bd comments TASK
--json`, through the configured host/client) for its full
`Kind: lifecycle-event-correction-v1` payload. Recover `operation_id`, `actor`,
`binding.event_id`, `reason` and every `evidence` pointer from that comment, and
repeat the `lifecycle-event-void` command above with those exact values (one
`--evidence` for each pointer). For an incomplete retraction, recover `target_void`
and repeat `lifecycle-event-retract` instead. Keep the switch ON and the original
issuing identity currently authorized for the retry. Do not share or take over
another actor. A missing/unrecoverable principal binding requires the
operator's normal identity reconciliation before retry.

When the original actor cannot be restored, or the operator decides not to complete
the cut, ANY currently listed operator (or its bound principal's actor) closes it
**without the original words**:

```sh
python3 admin.py --root ROOT lifecycle-event-abandon PROJECT COMMENT_ID --actor OPERATOR \
  --reason "Why this incomplete correction is abandoned" --evidence AUDIT_POINTER --operation-id UNIQUE_KEY
```

`COMMENT_ID` is the native correction comment `lifecycle-audit PROJECT` lists as
incomplete (its `corrections[].comment_id`). The kit reads that retained comment for
the exact binding and abandoned operation id, so the reason, evidence and key do not
have to be reproduced. The command is applicable ONLY to a correction comment that
has no journal entry: a void or retraction that already has a host entry (in effect
or retracted) is refused, and `lifecycle_void_writes` must be ON.

**An abandonment writes its OWN native comment.** The abandoning actor writes one
`Kind: lifecycle-event-correction-v1` comment through the same guarded native write
a void uses, and its payload names the abandoned comment (`target_void` and
`binding`), the operator, the reason and the evidence; the native comment time is
the abandonment time. Then the host record is written BESIDE the family
(`.lifecycle-void-abandons.json`). The abandoned comment is never changed or
deleted: it stays in place, and `lifecycle-audit` lists a row with status
`abandoned` (counted by `abandoned_correction_count`) whose `comment_id` is the
abandonment's OWN comment, whose `target_comment_id` is the abandoned comment, and
whose `native_operator_proof` is true only from that own comment. Backups resume
once every native correction comment is bound. The exact retry of the *abandonment*
with the same operation id reconciles the same native comment and record; a reused
id naming different content refuses.

**Any listed operator may abandon, and the author of the cut need not still be
listed.** The proof is the abandonment's own comment, so the operator who abandons
does not have to be the operator who cut the correction (kittrial-5bb.274 item 1).
That is what closes a cut whose author has left the operator list - a dead end
before this rule, because another operator was refused by the native-author check
and the departed author by the list. A **hand-added** store record - one with no
abandonment comment of its own by its operator, including one that names the true
author of the cut - is never proof: it is named in `abandon_problems`, the audit
reads `damaged` and the backup stays stopped until an operator reconciles it.

**The abandonment record is written BESIDE the family, never in it.** It lives in
`.lifecycle-void-abandons.json` in the project directory; `.lifecycle-voids/` keeps
only `void` and `retract` schema-version-1 members, so the released F0 kit (04ed25d)
reads the family unchanged. An `abandon` member of a schema-version-1 family is what
made the released reader report every lifecycle fact of every task unknown
(`lifecycle-void-journal-unreadable`) and its family audit `damaged`, so no version
of this kit writes one there. The store is part of this kit's coordination backup
(and only when it holds a record), and a restore installs or removes it with the
family, so the pairing round-trips. The backup manifest hashes the store's exact
bytes as a member (the `.lifecycle-void-abandons.json` key in the manifest's
`files`), so a sidecar whose store record was edited and rehashed no longer
restores. The store is created mode `600`, and a group- or world-writable store is
reported (`abandon_problems`, audit `damaged`) and stops the backup. A damaged or
unreadable store never changes a
lifecycle fact: it is reported (`abandon_problems`, audit `damaged`) and the
abandoned comment reads `incomplete` again, so backups stay stopped until an
operator repairs or re-runs the abandonment.

**Abandonment also closes a void whose journal entry was LOST**, not only a cut
before publication: a void that was in effect and whose family member was then
removed by hand leaves exactly the same unpaired native comment. The command
therefore prints this sentence before it writes, every time, on **stderr**, so the
command's stdout stays exactly one JSON document (also when the abandonment is then
refused):

```text
Before abandoning, rule out a LOST journal entry rather than a cut: compare the newest complete
backup's .lifecycle-voids-manifest.json with this project's live .lifecycle-voids directory. A member
<sha256>.json listed there but absent live is a LOST entry - restore that family from the backup
instead of abandoning. Abandon only when no complete backup lists a missing member, i.e. the
correction never took effect. Abandonment closes the comment for good: its exact retry is refused.
```

Rule a lost entry out FIRST, because abandoning discards a correction that was in
effect: list the family members the newest complete backup's
`.lifecycle-voids-manifest.json` names (`files`), compare them with the live
`.lifecycle-voids/` directory, and compare the manifest's
`native_corrections_sha256` with the current export's native correction generation.
The manifest is not a file of its own in the backup: it is the
`.lifecycle-voids-manifest.json` entry inside `backups/PROJECT.coordination.json`,
the coordination sidecar the backup writes next to the native backup. Print the
live value it must equal with
`admin.py lifecycle-void-generation PROJECT` (read-only; prints
`native_corrections_sha256` and names the manifest and sidecar). The manifest also
binds the abandonment store with a member hash, so a sidecar whose store record was
edited refuses the restore. A member the backup names but the live family does not
have was LOST, not cut:
restore that complete backup, or its family, instead of abandoning. Only when no
complete backup names a missing member, and the operator accepts that the correction
never took effect, is abandonment the right tool. The who, when and why stay in the
abandonment's own native comment and in the audit row, so the decision is never
silent. An abandonment is proved ONLY by that own native comment, authored by the
abandoning operator (any listed operator, or its bound actor - the cut's author need
not still be listed). A store record that lacks that own native comment - a
hand-added record, including one naming the true author of the cut - is named in
`abandon_problems`, makes the audit `damaged` and stops the backup.

**A cut ABANDONMENT is not a dead end.** The abandonment writes its own native
comment BEFORE its store record, so the process can die in between: the comment
exists, `.lifecycle-void-abandons.json` does not. That comment is host-guarded
native evidence, so the audit PARSES it (it no longer reads
`native-correction-payload-unclassifiable`) and lists it `incomplete` with the cut
it names. While that cut is still open the row carries the exact retry:
`retry_operation_id` (the abandonment's own operation identity) and
`retry_operator` (its actor), plus `target_void`/`target_comment_id`. Complete it
with the row's `reason` and `evidence` unchanged:

```text
python3 admin.py --root ROOT lifecycle-event-abandon PROJECT CUT_COMMENT_ID \
  --actor RETRY_OPERATOR --reason "the row's reason" --evidence "the row's evidence" \
  --operation-id RETRY_OPERATION_ID
```

which reuses the comment already on the tracker and writes the missing store
record; the cut then reads `abandoned`, `correction_status` `complete`, and backups
run again. **If the orphan's operator has left the operator list**, the exact retry
cannot be authorized (it requires that actor); ANY listed operator instead abandons
the SAME cut under a NEW operation identity, exactly as for an ordinary cut. That
later proved record closes the cut, and the orphan's own comment then reads
`superseded` by it (`superseded_by`, `duplicate_host_entry` true,
`superseded_abandonment_count` counts it) - never `incomplete`, never damage - so
the audit reads `complete` and backups resume. The re-listed original operator's own
exact retry then reconciles with that later record (`superseded_by` in the answer)
instead of failing with "already has a host entry". Nothing is ever deleted or
re-written, and a pending orphan (cut still open) keeps the backup refused.

**An abandoned correction is final.** This is the one rule stated for the retry: an
abandoned operation is never put into effect afterwards. The exact retry of an abandoned
void (or retraction) is refused, naming the abandoning operator and time,
and the audit keeps ONE row for that comment, `abandoned` - never an in-effect row
beside it, so nothing reads "voided, then abandoned". To void that event afterwards,
issue a fresh `lifecycle-event-void` under a NEW operation identity; the abandoned
comment itself is never paired. Two writers racing - the abandonment and the exact
retry - serialize on the project lock, and exactly one of them wins: whichever writes
first, the other is refused by name (the retry as abandoned, the abandonment as
"already has a host entry").

**One defined exception: an older kit re-opens an abandoned correction on a
rollback.** The released F0 kit (04ed25d) cannot see the abandonment store, so it
accepts the exact retry (see the rollback section below). When this kit reads the
project again it does NOT treat that as damage: the void in effect wins, the
abandonment row reads `superseded` and names the later host entry in `superseded_by`,
the audit reads `complete` (`superseded_abandonment_count` counts it,
`duplicate_host_entry` is true) and backups run. That reading is told apart from a
hand-added duplicate by the proof above: only a PROVED abandonment - one with its own
native comment by its operator - can be superseded, while a record with no such
comment stays `damaged`.

If another VOID key is now in effect, a current operator first records its linked
retraction with a fresh key/reason/evidence, then retries the incomplete operation
with the recovered exact values. If that newly published VOID should not remain
effective, retract it with another fresh audited key. Retain all comments and
host entries. If both the native payload and the abandonment are impossible,
preserve the stopped project and use a verified complete native/coordination backup
in an unused destination; never fabricate a journal entry to resume backups.

Authority is checked under the project and deployment configuration locks. A
currently listed operator's registered actor may act through the same bound
principal; another principal or an unreadable registry grants no exemption.
This intentionally extends the raw native-write operator exemption to a listed
operator's bound actor as well. Unbound actor names remain attribution on a
trusted host, not authentication. Contributor routes cannot issue corrections.
Registry damage proves no exemption for a lifecycle-shaped raw write. Ordinary
create, update, dependency, close and reopen requests do not need that exemption
and do not read the registry merely for this guard.

A correction binds the exact native event, original payload, parent task, native
author/time, and matching correction comment to `.lifecycle-voids/`. The comment
alone has no authority. An issued VOID remains effective after operator
replacement until a currently authorized operator records its linked retraction.
The original lifecycle event and labels are unchanged: affected derived values
are UNKNOWN with `voided` (or a specific binding/restore failure reason), including
historical scope and retry reads. An older pass cannot reappear by deleting or
changing the target event. Independent valid scopes keep their existing meaning.
Recorded release, rollback and capability-verification records are unchanged.
A host-made invalid entry that names an event belonging to another task makes the
entry's claimed task's whole lifecycle read UNKNOWN with its binding reason.
The actual event is retained once; no duplicate event row is invented. Limiting the
damage to the named event was considered and not taken: the reader cannot prove from
a damaged host record which task the entry was meant for, so the entry's own claimed
task stays UNKNOWN until an operator reconciles the family.
**A void does not stop a later record.** While the coordinator rules are off (the
default), after a void the assignee can record the same fact again under a new
operation id and every reader shows `passed` again; `lifecycle-audit` lists the new
record as questionable, because only approval and authorship evidence makes it
trustworthy, not the void. The `lifecycle_authors` coordinator rule closes this: it
limits `implemented`, `tested` and `lifecycle-scope` to the task's assignee or a
listed operator, and `reviewed`, `integrated`, `deployed`, `live-verified`, `enabled`,
`live` and a release deploy to a listed operator. Preview what it would refuse with
`admin.py lifecycle-authors PROJECT`, then turn it on with
`admin.py coordinator-rules on --rule lifecycle_authors --actor OPERATOR`.

Backups include this bounded family only when present, with a closed generation
manifest carrying every member hash, count, byte count and a bounded hash of the
complete native correction-comment generation. An older sidecar paired with newer
native correction comments is refused. Both target and native
comment bindings and the retraction graph must validate. An absent family leaves
legacy backup bytes unchanged. A trusted host restore restores issuance evidence;
it never re-grants the recorded operator. A copied native comment without the host
family remains unissued and is listed as incomplete by the audit. A native generation that differs from the sidecar requires
operator reconciliation and stays UNKNOWN.

The family has a lifetime limit of **1,000 records and 4 MiB per project**;
retracted VOID/retraction pairs still count. The writer reserves room to retract
outstanding VOID records. At the limit, retain the family and native evidence,
turn the writer OFF if necessary, and upgrade every reader/restorer to a kit with
larger validated bounds before adding corrections. Do not delete/prune old
entries or native comments to make space: doing so loses binding/history and
requires operator reconciliation.

Offline `lifecycle.py list --export FILE --journal PROJECT_DIRECTORY`,
`evidence-owed --export FILE --journal PROJECT_DIRECTORY`, and release selection
read the same family. Without a usable journal for this export's project, ordinary
facts and release targets keep main's answers, with additive
`corrections_consulted: false` and one note. Only events named by a native
correction comment in the export read UNKNOWN with
`lifecycle-corrections-not-consulted`. When that hides an otherwise reported release
row, evidence-owed refuses with a nonzero exit instead of a misleading empty or
partial list. A correction to a different fact does not suppress known debt, and
a genuinely debt-free export still returns an empty list with the note. Without
correction comments it preserves the owed releases (or a genuinely empty result)
and adds the consultation note. A nonexistent `--journal` directory is an error.
Another project's family or an ordinary folder without this project's native
identity does not establish consultation. A family is associated through exact
native correction comments; its absence can be established through the native
project database identity matching the export's issue prefix. The
writing release's local candidate report discloses an unconsulted family; the
endpoint validates each actual target before any effects.

Restore installs `.lifecycle-void-restore.json` before any member replacement and
clears it only after the complete family/native pair matches. A cut retains this
marker, and readers report UNKNOWN even if an earlier pass is still present.
Repeat the exact restore with its original manifest to complete it. A different
manifest, damaged existing family, or a legacy backup that would discard an
existing VOID family refuses; preserve the files and reconcile using a complete
VOID-capable backup. Do not delete the marker to make a partial restore look done.
This also refuses a backup whose manifest **and all family members** were
omitted while native correction comments remain, including an older-kit backup
and `--without-coordination`. The refusal retains an incomplete restore marker;
reads stay UNKNOWN, audit reports the incomplete corrections and backup refuses
the destination. Preserve it and restore a complete VOID-capable backup into an
unused destination.
There is **NO override**, including `--without-coordination`, for a family-less
backup that carries native correction comments. That flag can discard ordinary
coordination state; it cannot discard this correction evidence or its marker.

**Rollback:** an older kit ignores this family and can report the original fact.
It also refuses a sidecar containing these new paths. Before rolling the kit back,
take and retain a final complete backup using this kit. If both old and new readers
must agree, explicitly retract outstanding VOID corrections while this kit still
runs and retain their evidence. Turning the writer OFF does not retract corrections.
Never use an older kit to back up or restore a project with this family, or assume
its lifecycle report reflects the correction. Upgrade to a restore-capable kit to
recover the retained complete generation.


### Fenced credentials: restore and rollback (kittrial-5bb.607)

- **Rolling back** below the fenced credentials leaves them in the state file under their own keys. The
  older kit cannot use them (401), and it keeps them as they are.
- **Rolling forward** again: the new kit sees that another kit wrote the state, and suspends every fenced
  credential. With the service stopped, decide them: `admin.py fenced-credentials confirm` to keep them, or
  `admin.py fenced-credentials revoke` to end them. Revoke them if anything was revoked, disabled or
  restored on the older kit that should also apply to them: the older kit could not see them, so it changed
  nothing in them.
- **Restoring** with `--credentials revoke` on the new kit revokes them too. A restore made by an older kit
  cannot, but the roll-forward suspension above catches it, even when the restored bytes are identical to the
  live ones: the new kit's record names the file's identity (inode, mtime, size and device) as well as its
  sha256, and an older kit's restore always writes a new file. (An earlier note said a content hash was enough;
  it is not, for exactly that byte-equal case.)
- **Hand copies fail closed:** a state file put in place by `install`, `cp -a` or `rsync -a`, or an office
  copied to a new disk, is a new file, so its fenced credentials are suspended until you confirm or revoke them.
  A `mv` within one filesystem keeps them trusted.

### Web integration marks: restore and rollback

`restore-new SRC DST` requires an unused destination with a DIFFERENT project
name. Web integration marks retain their source name. The command preserves
these files as evidence and prints a loud warning: **marked eligibility does
not survive this restore**. Successful data restore (rc 0) is not preserved
mark authority. Lifecycle audit reports the formerly marked integrations as
questionable in DST; they cannot qualify later contribution bases through mark
authority. Retain the complete source backup and have an installation operator
reconcile eligibility before continuing integrations. Re-granting web access
does not rebind historical marks. A marks-free legacy backup restores no marks;
absence in that backup does not establish absence in its source.

**Rollback:** never use an older kit to back up or restore a project holding web
integration marks. Its backup can return rc 0 while omitting the family and
replacing the complete newer sidecar; its restore refuses a sidecar containing
the new paths. Before downgrade, stop writers, take a complete backup with the
mark-capable kit (native state, coordination sidecar and operation journal),
and retain an immutable copy OUTSIDE the older kit's normal backup destination,
with the capable kit and restore procedure. Older readers ignore marks, so they
cannot recognize marked integrations as acceptable later bases. Perform recovery
with the mark-capable kit and honor the renamed-destination warning above.

### Interview links and web-state rollback

Interview links are off unless `interview_links_enabled` is `true` in
`deployment.private.json`. Binding a link also requires HTTPS (TLS) and a
configured HTTPS public origin (`public_origin` in the private office JSON,
forwarded as `--public-origin` to `http_service.py`): without both, the
inviter's Interviews page reports the missing prerequisite and every guest bind
is refused (`503` without `public_origin`, `403` over plain HTTP). Guest
session lifetimes are configured in the same private office JSON (or web
service flags): `interview_session_idle_minutes` /
`--interview-session-idle-minutes` (60 to 4320 whole minutes, default 1440 =
24 hours) and `interview_session_absolute_hours` /
`--interview-session-absolute-hours` (24 to 336 whole hours, default 168 =
7 days; never shorter than the idle limit). An optional `interview_rate_limits` object changes
the guest traffic budgets. Its keys and defaults are `misses` (30),
`miss_window_seconds` (900), `miss_interval_seconds` (10),
`view_interval_seconds` (3), `views_per_hour` (60), `read_interval_seconds`
(3), `write_interval_seconds` (2), `writes_per_interview` (300), and
`forget_interval_seconds` (60). Values are whole numbers from 1 to 3600.
Invalid settings use the defaults and are reported to the service log. The
check code still permits five wrong attempts per link. Guest labels are
NFKC-normalized and case-folded before comparing with account names or
whole-word role names, and must contain at least one letter or digit;
cross-script confusables (such as Cyrillic lookalikes) are an explicit non-goal
so non-Latin names remain usable without restricting scripts.

**Pre-production dependency before enabling `interview_links_enabled`:** Do not
set `interview_links_enabled` to `true` in production until Slice 3's
`disable_user` hook is deployed. Without that hook, disabling an inviter leaves
already-bound link records in `bound` state until the guest's next request, so
an inviter who is disabled and re-enabled before the guest returns would allow
the guest's previous session to continue answering.

Stop the office service before changing versions. On the interview-capable kit,
run `python3 admin.py --root ROOT interview-links prepare-downgrade` before
starting the older kit. It disables flagged interviewer agents and revokes any
ordinary credentials they hold. The command reports the affected ids. The older
kit cannot find fenced interviewer credentials in its ordinary credential table.
Skipping preparation leaves any stray ordinary credentials and agent settings
as they were.

After running a kit older than interview links, keep the service stopped and run
`python3 admin.py --root ROOT interview-links revoke-unfinished --reason "upgrade after rollback"`
with the upgraded kit before starting it. If the rollback was because of
interviews, set `interview_links_enabled` to `false` before upgrading. The command
ends unfinished guest sessions, revokes their links and unpaired fenced interview
credentials, and clears any project access and grants on flagged interviewer
agents. It reports the changes. Inviters see the ended links in My work and on
the interview page, where they can re-issue them if needed.

When `restore-new --restore-http-state` restores a backed-up web state, it revokes
unfinished interview links before publishing the state. It also revokes their
fenced interview credentials and any unrevoked interview-scoped fenced credential,
even with `--credentials keep`. The restore report lists the affected links and
credentials. Inviters see a restore notice in Orchestra when the service returns.

Each project with interviews also writes a private `backups/PROJECT.interviews.json`
and durable `backups/PROJECT.interviews.last-complete.json` (mode `0600`) beside the
project backup. `backup-status.json` and `backup-copy-run.json` record their SHA-256
digests, and `backup-copy` copies both files off-machine. `restore-new` verifies the
interviews backup before creating the destination; pass `--without-interviews` to
restore the tracker and coordination data when both interviews copies are unusable.

### Assignee hand-backs: restore and rollback

`admin.py backup` collects `<project>/.assignee-followons/` with the rest of the
coordination sidecar and `restore-new` validates and restores it, so a restored
project still honours an open hand-back. The journal is OUTSIDE the tracker: a
backup taken by an older kit while the deployment is rolled back silently omits
it, and every recorded hand-back then reads inert (the `.336` coordinator move
stands) until it is re-recorded.

**Recording one from the host.** An installation operator records or withdraws a
hand-back without a bound coordinator key or a web account:

```sh
python3 admin.py --root /path/to/root followon --project PROJECT --actor OPERATOR --file payload.json
```

The payload's own `operation` chooses the write: `{"schema_version":1,"operation":
"record","task":"TASK","text":"..."}` or `{"schema_version":1,"operation":"withdraw",
"target":"FOLLOWON_COMMENT_ID","reason":"..."}` (the shapes and their bounds are in
[CLI_CONTRACT.md](CLI_CONTRACT.md)). `--actor` must itself be on the installation's
operator allowlist (`operators` in `deployment.private.json`, read strictly), the
recorded actor is exactly that name, and a payload that carries its own `actor` must
name the same one; a non-operator caller or a differing payload actor is refused
before a lock is taken and nothing is written. The command calls `followon.apply`, the
same function the web route and `coordinator followon` call, under the project's
`.coordination.lock` (and the deployment configuration lock), so validation, fact
derivation and the journal cannot drift between the routes.

**Comment attention and a hand-back.** A newer coordinator comment on an open assigned task requires the assignee to read and acknowledge it; a recorded hand-back separately holds the implementation move until resolved.

**An older kit refuses to restore a backup that holds `.assignee-followons/`.**
Its fixed coordination-sidecar path whitelist does not know the journal, so its
`restore-new` fails for the whole project with
`ValueError: Invalid coordination backup path` and leaves nothing behind.
`--without-coordination` does not get around it: the older kit reads the sidecar
as usable and refuses that flag, and the same path validation still fails. To restore
such a backup into an older kit, either **restore with this kit or a newer one**
(`admin.py` from a checkout is enough: it can restore while the deployment still
serves the older kit), or **remove `.assignee-followons/` from a COPY of the
backup** first and restore that copy — the hand-backs are then absent (inert),
not silently half-applied. Before rolling back, take and retain a complete
backup with this kit; after rolling forward, restore that sidecar or re-record
the hand-backs.

### Delegations: before the release, restore and rollback

From kittrial-5bb.407 an agent holding a project's coordinator grant accepts or verifies
a reference or capability record **only within a person owner's delegation**
(docs/HTTP_DEPLOYMENT.md, "Delegated record acceptance"). An agent that accepted records
without one is refused once this release is deployed.

**Before deploying it**, record a delegation for each project whose coordinator agents
accept records: the owner on the Settings page (*Delegated decisions*), or an operator
on the host:

```sh
python3 admin.py --root /path/to/root delegation-record --project PROJECT --actor OPERATOR --file payload.json
```

Then check, read-only, that every agent holding the grant is covered:

```sh
python3 admin.py --root /path/to/root delegation-check --project PROJECT --state /path/to/web-state.json
```

`uncovered` lists the agents still without one.

**A missing or unfinished restriction never restores authority.** Each grant, narrowing and
revocation is a comment plus its host journal entry; only the pair grants authority. If a
delegation comment has no matching journal entry (loss, damage, or failure between
comment and publication), the decision grants nothing, including its earlier wider scope.
An unreadable ordering also fails closed. The list and `delegation-check` explain the
unhonoured evidence. Older evidence is not assumed harmless: losing an older grant from an
ambiguous two-grant history, or an older revoke before a legacy narrowing, must not grant
authority either. A damaged decision therefore stays inert regardless of comment order.

**Recovery:** first read the decision and reconcile the error/unknown outcome; do not delete
its comments or fabricate a receipt to resurrect the old grant. A current person owner uses
the web delegation form with a NEW decision (or a configured operator uses
`delegation-record` with a new decision), explicitly choosing the intended current scope and
grantee. Confirm that new decision with Settings or `delegation-check`, and supply its ID on
future agent acceptances. The damaged decision stays inert; a fresh legitimate delegation
does not require repairing it. A write to an ambiguous/unhonoured decision returns 409 with
this recovery instruction, rather than silently creating a second grant on it.

**Backups.** `admin.py backup` collects `<project>/.delegations/` with the coordination
sidecar and `restore-new` validates and restores it. A delegation is honoured only with
its journal entry, so a restore without it voids every delegation (the comments stay,
inert). **An older kit refuses to restore a backup that holds `.delegations/`**, exactly as
for `.assignee-followons/` above: restore with this kit or a newer one, or remove
`.delegations/` from a COPY of the backup. **Rolling back** to a kit before this release
removes the delegation rule altogether: agents accept as they did before (the own-party
refusal still holds), and the delegation records read as ordinary comments.

**Attested decisions** (kittrial-5bb.454 r2). `admin.py backup` collects `<project>/.decision-attests/` the same way, and
`restore-new` validates and restores it. `restore-new` always makes a new name, as it refuses the same one, and a record
binds its project's name: a new name is a new project. So every row it restores reads `not-attested`, on purpose, and stands
gated, until a person owner of the new project attests it again (the decision's page, or `admin.py decision-attest`). A
coordinator cannot do that for them, here or after a lost journal: only an owner or an operator attests a row whose old
attestation can no longer be read.
Adoptions elsewhere that pin the old name stay on the old name. An older kit refuses to restore a backup that holds the
journal, as above.

### The claiming setting: restore and rollback

`<project>/.claiming.json` holds whether workers may claim open tasks (`open`, the
default) or only the project's coordinators assign work (`assigned`). It is written
by the web Settings page and by `admin.py project-setting PROJECT --claiming VALUE
--actor OPERATOR`, collected by `admin.py backup` with the coordination sidecar,
and validated and restored by `restore-new`. A damaged file is carried byte for byte
and reads back restrictive (`assigned`), never as the permissive default.

**Rollback:** an older kit ignores `.claiming.json` entirely. A project set to
`assigned` therefore reads as **open** again as soon as the older kit serves it, and
workers can claim unassigned tasks until the setting is written again by a kit that
knows it. This is a behaviour change, not just a missing label: before rolling back,
record the value (and, if it matters, take a complete backup with this kit), and after
rolling forward set it again on the Settings page or with
`admin.py project-setting`. An older kit also refuses to restore a backup that holds
`.claiming.json` (its coordination-sidecar whitelist does not know the path); restore
such a backup with this kit or a newer one, as with `.assignee-followons/`.

## Install on Linux

Use an ordinary service account with a writable home, Python 3.10+, user systemd, and HTTPS access to GitHub release assets. Copy this kit to `/home/beads/beads-team-kit` in this example. Each deployment needs its own root, port and service name. Installation refuses unmanaged binaries or an existing service with the same name.

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime install --port 13317 --unit beads-team.service
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime add-project example
```

`add-project` initializes the project, records the standard native configuration, provisions the project's merge slot (idempotently) and performs the initial backup. A project whose slot is missing refuses `merge-check`, `merge-acquire` and `merge-release` with an error naming the `merge-create` coordination operation, which is also the manual repair for a project created before this behavior. **One creation at a time per HOST** (not per project): while any creation runs (`add-project` or the web interface), an `add-project` or `restore-new` of another name is refused at once with `Another project is being created on this server right now (NAME); wait for it to finish, then run this command again`, and `retire-project` of any project is refused. An operator's script that creates several projects should wait and retry when that sentence appears.

Project names use 2–24 lowercase letters/digits, starting with a letter. To use a project in the web interface (`http_service.py --backend endpoint`), a superuser then registers it there under the same name; the web service never creates canonical projects ([HTTP deployment](HTTP_DEPLOYMENT.md#projects-on-the-endpoint-backend)). After upgrading a web service, run its upgrade check once: `http_service.py --state <STATE> --list-unconfirmed-projects` lists project records made by an older kit that the service now refuses until a superuser confirms or archives them. Run these commands as the service account. An administrator should enable its user manager at boot and after logout:

```sh
sudo loginctl enable-linger beads
loginctl show-user beads -p Linger
systemctl --user is-active beads-team.service
```

The database listens on loopback only. Its generated credential is stored in the runtime's `deployment.private.json` (0600); runtime permissions are 0700. **The file is required**: since kittrial-5bb.156 every write through the endpoint reads it (and the password in it) before anything else, so a runtime without it, or with a file the endpoint's user cannot read, refuses every write with the endpoint's own line naming the file (over the web: 503 `server_configuration`). `prepare` writes it; a scratch runtime made by hand for a check needs one too. Contributors do not need the SQL password. Do not publish this directory or open the database port on the network. The installer configures metrics off for this deployment. **One rule for a symlinked `deployment.private.json`: it is FOLLOWED**, by every reader of that file (host commands, the endpoint, the web service and a checkpoint alike); a link is not refused here and not refused anywhere else.

The kit runs `bd`, `dolt`, the HTTP service and the endpoint with `HOME` set to `<runtime>/home` and `BD_DISABLE_METRICS=1`, so Beads keeps its configuration inside the runtime and its usage metrics stay off; the kit writes nothing to the service account's own home directory. What that variable suppresses is bd's own telemetry, not anything the kit adds: with metrics on, bd 1.2.2 leaves a detached child that writes `$HOME/.config/bd/config.yaml` (`metrics: disabled: false`, upstream's event endpoint) and queues usage events under `$HOME/.beads/eventsData/` (`*.evtq` and `eventkit.lock`) just after a command such as `bd --version` returns. `bd metrics off` and `BD_DISABLE_METRICS=1` stop that child; the release tool sets the variable for its own run checks for the same reason (kittrial-5bb.166), and starts `dolt` there with `DOLT_DISABLE_EVENT_FLUSH=1` so that `dolt version` does not re-execute itself as a detached `dolt send-metrics` child (see docs/OFFICE_SERVICE.md; dolt's `metrics.disabled` global setting alone does not stop it). A runtime created before this change keeps working without a `home` directory: the environment variable alone keeps metrics off. Rollback note: an older kit reads Beads' configuration from the account's home directory instead, so before rolling back make sure `~/.config/bd/config.yaml` there has metrics disabled (`bd metrics off` as that account), or Beads turns its metrics on for a runtime that was created by this kit. Dolt's own global configuration is pinned to the runtime by `DOLT_ROOT_PATH` and is unaffected.

**A reverse proxy in front of the web site** has its own limit on a request body (nginx `client_max_body_size`, 1 MiB
by default). Raise it to at least the per-file limit of task files (`task_files.max_file_bytes`, 25 MiB by default),
or uploads near the limit are cut before they reach Orchestra. Check it through the address people use:
`admin.py task-files proxy-check --url https://SITE` sends one unsigned test upload of that size. Orchestra's own
401 means it passed; a 413, another answer or a cut connection is said with the setting to raise. Nothing is stored
(`--bytes N` checks another size, `--cafile FILE` names the site's certificate).

If initial installation fails, it stops the service and preserves files for inspection. Do not rerun by deleting the runtime: investigate the service journal first. Repeating installation of an already initialized deployment checks its pins, port and connectivity.

## Connect a contributor

Requirements governance is part of the complete backup sidecar and operation
journal set: `.requirements-governance.json`, its optional restore binding
`.requirements-governance-source.json`, and `.requirement-owner-requests/`.
New creation intents start simple; old creations and backups with no history
remain governed. Restore does not choose a mode. Preserve this set when moving
a project; use the [requirements snapshot command](REQUIREMENTS.md) for offline
owner-evidence export. Operator requirement-apply/backfill authority remains
unchanged in both modes.

**Rollback and restore of simple requirements.** A release predating owner requirements editing can restore
a backup of a project that has never had these sidecars. It refuses a backup
containing `.requirements-governance.json`, `.requirement-owner-requests/` or
`.requirements-governance-source.json` with `Invalid coordination backup path`.
Restore those backups with this kit or a newer compatible kit. A backup taken
by that predecessor omits these files: its restored project is governed, and
owner-accepted requirements cannot be read because their governance history is
missing. Keep the current kit's complete backup when rolling back; an older
kit's successful backup does not preserve owner requirement authority.
The optional `owner_decision` binding in an existing owner request receipt does
not change this restore limit for a release predating owner requirements editing. Current backups preserve
and validate the binding. An interrupted acceptance without a binding keeps the
old operation unknown; the owner reloads the requirement and accepts again with a
new request key. For a legacy interrupted acceptance with a readable draft, the owner edits that
draft and accepts the new revision. Unreadable history still needs host operator
reconciliation.
Neither action completes the unbound old operation or invents its decision.

The failed-creation recovery panel lists at most 20 of the current owner's pending
creations and reports the exact total and whether more remain. A request needing an absence proof reads
one native export and one complete native membership list, then reuses the validated
request-label index for those items. An unreadable receipt affects its own item;
an unreadable native absence proof refuses clearing. The clear action checks a
fresh absence proof and the exact receipt hash under the existing locks.

Configure the [server-owned project entry point](ONBOARDING.md) so new workers can start from an empty directory using a single SSH onboarding command. Its private instructions are included in coordination sidecar backups.

Install Python 3.10+ and OpenSSH on their machine. Configure an SSH alias `beads-team` for the server/service account with their own key; verify the server host key on first connection. Confirm an ordinary `ssh beads-team` works before using the noninteractive client.

Copy `client.example.json` to `client.local.json`, adjust the host and paths, then run. The
copied `"forced_command": false` is today's behaviour; a contributor whose key is confined
sets it to `true` (see [confine contributor keys](#confine-contributor-keys-with-a-forced-command)):

```sh
python client.py --config client.local.json --project example --actor alex/session1 -- ready --json
python client.py --config client.local.json --project example --actor alex/session1 -- refresh
python client.py --config client.local.json --project example --actor alex/session1 -- view
```

Keep local config outside committed project content or ignored. The client transports arguments and UTF-8 file contents as JSON over SSH. It does not copy source code or run builds. `--body-file`, `--design-file`, `--file` and `-f` read files on the contributor's machine. The endpoint exposes the routine issue commands; setup and maintenance use admin.py on the host.

Copy templates/READ_ME_FIRST.md and docs/WORKFLOW.md into each project repository, fill in project details, and add links to README and AGENTS.md. This makes the entry instructions discoverable by later agents without needing a pasted chat message.

## Confine contributor keys with a forced command

The endpoint (`endpoint.py`) is what enforces the kit's authority rules: the operator
allowlist on every host command, endpoint writes that always stay `unverified`, the
reserved comment prefixes, the HTTP actor-shape reservation, and the runtime `--root`.
Those rules bind a caller who cannot choose the remote command, and nothing else. The
shared service account is shell-trusted (see the README), so a contributor key without a
forced command can run `admin.py` or `bd` directly and every rule above holds only against
a cooperative caller. A forced-command entry makes the boundary real for that key.

`ssh_forced_command.py` is the `command=` value of a contributor key's `authorized_keys`
entry. It gives the key exactly one capability - running the configured endpoint - and
nothing else:

* only the endpoint path(s) the entry names can be selected; another program, `admin.py`,
  `bd` or a shell is refused;
* `--root` is fixed by the entry, so the caller cannot point the endpoint at another
  runtime, and no `--authority-store`, `--authority-lock` or `--require-authority` flag is
  ever passed;
* `SSH_ORIGINAL_COMMAND` is used only to select the endpoint; any other program, any flag
  and any extra argument is refused on stderr with status 2, and nothing runs.

Print the two exact lines for a public key with the helper:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
  authorized-keys --key-file ~/alex.pub
```

The contributor line is the confined entry; the operator line is the bare key, deliberately
unrestricted because the host commands need a shell. They are alternatives for different
keys: install exactly one entry per key, and grant the operator line only to an allowlisted
operator. The helper refuses a line that already carries options, a private key, a second
key line, or paths or an interpreter that cannot be quoted safely inside the entry. It
prints the interpreter as an absolute path with `-E -s` (ignore `PYTHON*` variables and the
user site directory; not `-I`, which would also drop the script's directory from
`sys.path`), and it refuses a `--python` outside the same bare-name-or-absolute-path
character class as `--root`, so `--python '$(touch${IFS}/tmp/canary)python3'` is refused
instead of printed into an entry the account shell would expand on every connection.
Before printing, an absolute `--python` path must exist, be executable and report Python
3.10 or newer to a short version probe; otherwise the helper refuses with one sentence.
A bare interpreter name is left unchanged and resolved through the server account's `PATH`
when SSH starts the forced command, so use an absolute path when the interpreter must be
checked before the line is installed.

Confinement binds the key to the endpoint, not to an actor. A confined key still
self-declares its actor on every request, exactly as an unconfined one does; what the
forced command protects is the operator-gated and reserved operations, which a contributor
key could otherwise reach by running `admin.py` or `bd` directly.

### Bind a key to its projects

A confined key may name any project of the runtime. To bind it, print its line with the
projects it may use (kittrial-5bb.193; rule 1 of
[COORDINATORS_PER_PROJECT_DESIGN.md](COORDINATORS_PER_PROJECT_DESIGN.md)):

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
  authorized-keys --key-file ~/alex.pub --project alpha --project beta
```

The printed line carries `--project alpha --project beta` after `--endpoint`, and repeats
the names in the key comment (`orchestra-projects=alpha,beta`) so the file can be read by
eye; the binding is the arguments, never the comment. Only that line is printed: the
operator line is a shell, and a shell is every project. Each name must be a project of
this runtime. The client configuration does not change (`"forced_command": true`, as for
any confined key), and the project stays in the request.

What a bound key is answered: for one of its projects, exactly what any caller is
answered. For any other project, whatever the action (raw `bd`, `session register`,
reviews, the merge slot, lifecycle facts, views, everything the endpoint has), `ValueError:
Unknown/uninitialized project`, the answer for a project that does not exist: the key
cannot tell another project from none. Nothing of the other project is read first. The
three actions that exist only for the web service answer that they are available only to
the web service.

What it does not do: the key still names its own actor, any actor, inside its projects. Name
a principal as well (below) to confine the actor too. And it binds only a key whose ONLY line
in `authorized_keys` is the bound one. A key that also has an unrestricted or an unbound line
is not bound: replace that line. A line printed by an earlier release of the kit is served
by that release's wrapper, which knows no `--project` and refuses the line outright (its
own argument check), or, if the line names no project, binds nothing.

Read what is installed, without changing anything:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime authorized-keys-list
```

It reads `~/.ssh/authorized_keys` of the account that runs it (`--file` for another file)
and prints, for every line: its number, the key's type, fingerprint (as `ssh-keygen -l`
prints it) and comment, and its `kind`: `unrestricted` (no `command=`: the account's
shell, outside every rule of the kit), `confined` (the kit's forced command, any project),
`bound` (with its `projects`), `other-command` (a `command=` that is not the kit's
wrapper; said, not judged), `over-long` (a `command=` longer than
`AUTHORIZED_KEY_COMMAND_MAX` characters, whose tokens this listing did not read: it is
served as printed) or `unreadable`. For the kit's lines it also prints `other_kit`
(the wrapper or the endpoint the line names is not the installed kit's file: after an
upgrade of an office installation, a line that names `releases/<ID>` keeps running that
release), `names_release` (it is the installed kit today but names its release folder, so
it becomes `other_kit` at the next upgrade), `other_root`, `missing`, arguments the wrapper
does not know and projects that are not projects. `attention` lists the line numbers to
look at. `principal` is the principal named on the line (`lane:NAME` or `person:NAME`), or
null. The summary counts both kinds of binding: `bound` for every bound line and
`principal-bound` for the lines that name a principal; a line bound only to a principal is
`bound`, not `confined`. A repeated principal (`--principal` twice) and an ill-formed one
are under attention, because the wrapper refuses such a key.

### Bind a key to its principal

A confined key may name any actor. To bind it to a principal - a lane, in the
`lane:NAME` form (`person:NAME` is accepted too, and is a different principal) - name
the principal when the line is printed (kittrial-5bb.194; rule 2 of
[COORDINATORS_PER_PROJECT_DESIGN.md](COORDINATORS_PER_PROJECT_DESIGN.md)):

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
  authorized-keys --key-file ~/alex.pub --principal lane:orc-coord --project alpha
```

`--principal` and `--project` are independent: a key may be bound to projects, to a
principal, or to both. The printed line carries `--principal lane:orc-coord` after the
projects and repeats it in the key comment (`orchestra-principal=lane:orc-coord`); the
binding is the argument, never the comment. Only the confined contributor line is printed,
as with `--project`: an operator line has a shell and cannot be bound. A line that names a
principal twice is refused, as a project named twice is.

What a key bound to a principal is answered: a request whose actor the project's session
registry (`projects/PROJECT/.sessions.json`) gives to that principal is served exactly as
any caller is; every other action is refused before anything runs, whichever actor the
request names, with a sentence naming the principal and the actor. An actor that has no
entry has no principal and is not this key's. **The exception is a session registration**:
`session register` under a bound key is allowed and records the new actor under the key's
principal, so the new session can then act through that key. It is the only exception, and
only when the first argument is exactly `register`; a `session resume`, `session run` or
`session show` as another actor is refused like any other action. `session show` prints the
principal the actor belongs to (`principal`); on an installation that has never written an
owners map the key is omitted, so the answer is the one this kit gave before rule 2.

#### First call and pre-registration checks

Because a new lane owns no registered actors in the project initially, a bound key's
**first kit call must be `session register`**. No other call can precede registration or
be used as a pre-registration check:
1. `client.py` requires `--actor` for commands other than `session register`, refusing locally
   before any connection is attempted (`Supply a short contributor/session actor`).
2. If an actor is supplied, the endpoint's principal gate refuses the request before execution
   (`This key is bound to principal lane:NAME and may act only as actors that principal registered in this project`).
Consequently, a newly set-up lane cannot read served documentation (such as `docs sessions`
or `docs start`) through the kit client until *after* registration. The worker must read startup
instructions and registration guidelines directly from its local repository clone.

#### Checking a bound key without registering

To verify that an authorized_keys entry is installed and working without registering (or without making an actor):
- **On the server**: Run:
  ```sh
  python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime authorized-keys-list
  ```
  (pass `--file` only to inspect an authorized_keys file other than the account's own `~/.ssh/authorized_keys`). The command shows what each line is bound to (`projects` and `principal`) and puts under `attention` any lines that do not point at the installed kit (`other_kit`, `names_release`), or have a repeated or ill-formed binding (`principal_repeated`, `principal_ill_formed`, `project_repeated`), missing files, or unreadable lines.
- **On the client**: Test network and SSH authentication using plain SSH without the client wrapper:
  - With no command:
    ```sh
    ssh -T USER@HOST
    ```
    The forced-command wrapper answers on stderr with exit status 2:
    ```text
    ssh_forced_command: no endpoint selected: this key runs only the configured endpoint; a client with "forced_command": true sends its path
    ```
  - With a command:
    ```sh
    ssh USER@HOST exit
    ```
    The forced-command wrapper answers on stderr with exit status 2:
    ```text
    ssh_forced_command: this key may not run 'exit'
    ```
  Both exit status 2 refusals confirm that SSH authentication succeeded and the key is properly confined to the forced-command wrapper.

An actor that existed before the key was bound (an older coordinator, a legacy name with no
registration) keeps its name and its history if it is given to the principal once by the
writing host command:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
  adopt-actor alpha alex/session1 --principal lane:orc-coord --actor OPERATOR \
  --reason "the lane he coordinates in"
```

The command refuses a name that appears nowhere in the project (no session registration, no
owner entry and no tracker row names it), so the audit is not a place to invent an actor. An
ASSIGNEE on a tracker row counts as naming the actor, so a row assigned to a name makes that
name adoptable exactly as a row's author does; the check is a guard against a mistyped name,
not proof that the actor ever acted. A name on the deployment operator allowlist is not
exempt: until a session registration, an owner entry or a tracker row in the project names
it, a coordinator's listed name cannot be adopted there. It
refuses a name on the deployment operator allowlist that another principal owns in another
project: the one operator list must mean the same lane everywhere. It records in
`<runtime>/actor-adoptions.audit.json` who gave which actor to which principal, when and why
(`admin.py actor-adoptions [PROJECT]` prints it), and reports `previous` when it moved an
actor this project already gave to a different principal. It writes nothing when the project
already gives the actor to this principal.

**The command takes the deployment lock, but never for long** (kittrial-5bb.223 finding 1;
bounded by kittrial-5bb.218, note N1 of the .223 review). The existence check - the
`bd export` that reads the tracker for the name - runs BEFORE the lock, and the registry
write takes the project's coordination lock (`.coordination.lock`) with a 10-second wait
inside it: a holder past that is stuck, and the command refuses with `Nothing was changed:
the coordination lock of project ... is still held` instead of hanging. So while the
command runs, other deployment changes (`operators add`, a deployment switch,
`--set-server-limit`) may wait up to 10 seconds and then refuse with a sentence that names
an adopt-actor run as a possible holder; nothing else is affected. **Each of
`--principal`, `--from`, `--actor` and `--reason` may be named at most once**: a flag given
twice is refused (the value recorded would otherwise be the last one, silently), and an
abbreviated spelling (`--princ`) is refused by the parser itself.

**Moving an actor that another principal already owns is not the same plain command.** Once
a project's registry gives an actor to a principal, `adopt-actor` refuses to give it to
another unless the command names the owner it has now with `--from PRINCIPAL`; the audit
entry for such a change carries `"moved": true` beside `previous`. Without `--from` the
refusal changes nothing, so one mistyped actor cannot take a lane's identity and record away.
**Nothing removes an owner**: there is no command that takes an actor back to "no principal",
and a wrong owner is corrected with `adopt-actor ... --from`. The audit is a short history:
it keeps the newest 200 entries and drops the oldest silently; it is a record of recent
adoptions, not a complete ledger (the registry's owners map is the authority). A kill between
the command's two writes leaves an audit entry for a move that did not happen: the audit is
written first, so the registry can still give the actor to the principal it had, and running
the same command again appends a second identical entry. Read a `moved` entry against the
registry.

**What this section does not do.** Rule 2 binds only BOUND keys. A line with no
`--principal`, a key bound only to projects, and a line printed by an older release all act
as every actor until slice 4 (bound keys only), and a line of an older release stays outside
even then. A lane still passes its own work until rule 3 (slice 6): its actor may approve its
own contribution and take its own merge slot. A principal named with no `--project` reaches
every project of the installation by registering there first; `--principal` alone limits the
names a key may use, not the projects it can reach. And `operators add` does not look at the
owners maps: an actor adopted by two principals and listed afterwards belongs to both, in its
own project each. Adopt or move an actor before putting its name on the operator list.

`session register` under a bound key is unbounded, and every bound request parses the whole
registry: one lane can slow the others by registering in a loop (the registry was 16.6 kB
with 53 entries in the review's run, and 40 registrations took 35 s). Nothing here caps that;
slice 4's bound-keys-only rule and the operator list are what bound who may register.

Removing a coordinator whose lane is simply replaced: remove its `authorized_keys` line (its
principal binding goes with the key), and do not start with `operators remove
--confirm-revoke`, which makes every void, integration revert, retraction and proposal record
it authored stop counting. Take a name off the operator list only when that effect is what is
wanted.

**Downgrade limit.** The registry gains one key, `owners` (actor to principal). This kit
writes that key only when it is non-empty: an installation that configures nothing still
writes the registry exactly as before, and an older kit reads it. Once an actor is adopted,
or a session is registered under a bound key, the registry carries `owners`, and an older
kit's validator refuses a registry with the unknown key. That older kit then refuses
`session show`, `session resume`, `session register`, `session run start` and
`actor-standing` for the project, **and `admin.py backup PROJECT` fails for it with status
incomplete**; every key bound with `--principal` is refused (its wrapper does not know the
argument), while `bd` itself, `work` and `review` keep working. Before rolling back to a kit
without rule 2, remove that map from `projects/PROJECT/.sessions.json` first (and the binding
from the keys), or the older kit cannot read the registry, cannot back the project up, and
refuses every such key. The same applies to a coordination-sidecar backup taken after an
adoption. [OFFICE_SERVICE.md](OFFICE_SERVICE.md) repeats this beside "Binary pins on
rollback".

### Accept bound keys only

An installation can be set to accept bound keys only, so a line that leaves a key bound to
nothing - no project to reach, or no principal whose actors it may be - is refused by the forced
command before the endpoint runs (kittrial-5bb.196; slice 4 of
[COORDINATORS_PER_PROJECT_DESIGN.md](COORDINATORS_PER_PROJECT_DESIGN.md), and Migration steps 6
and 7):

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
  bound-keys-only on --actor OPERATOR
```

The command has three actions: `status` prints the setting, the last recorded change, whether the
two agree (`audit_agrees`, with a warning when an older kit or a hand edit changed one without the
other) and the lines that turning it on would refuse; `on` and `off` flip it. `audit_agrees` is
`null` with `audit_note` `no entry` when no flip was ever recorded: a value hand-set to on with no
audit entry does not read as agreeing, and `status` says so. Both `status` and
`on` read the authorized_keys file named by `--file` (default this account's
`~/.ssh/authorized_keys`) and report `would_be_refused`: the lines of this kit and this root that
the setting refuses, or would refuse while it is off. So the operator sees what `on` is about to
cut off before it happens, and `on` prints BOTH groups after reading and building them and
BEFORE it writes the flip, so a slow or failing read of the keys file never leaves the setting
on with nothing printed. The keys file is read at most its first 1 MiB, and `would_be_refused` names at most
20 line numbers with `would_be_refused_more` (and an "and N more" in the note) saying how many more
there are, so a hand-written file cannot flood the terminal; `status` reports the same
`would_be_refused`, `would_be_refused_more` and `truncated` fields with the same warnings, so the
preview it prints is never incomplete without saying so (kittrial-5bb.250 F1). **`on` refuses to
turn the setting on when the keys file cannot be read or was only partly inspected** - a file that
is missing, a directory, a fifo (which this command refuses to wait on), or larger than the 1 MiB
bound: an operator who cannot see what will be cut off must say so deliberately, with
`--without-preview`, and the refusal names that option; nothing is changed by the refusal
(kittrial-5bb.250 F2, the coordinator's decision). The preview decides by ONE rule, in three
groups (kittrial-5bb.265): **refused** - a line whose command is EXACTLY the shape
`authorized-keys` prints: one ABSOLUTE interpreter path, then the two words `-E` and `-s`
BOTH, alone, in the printed order (no partial flag set - a line without `-E` obeys
`PYTHONPATH` if sshd passes the environment - no combined `-Es`, no `-W` that takes the
wrapper path as its own value, no `-i`), then this kit's wrapper by absolute path as the
next word - or the wrapper path as the first word. The first word must be the absolute
path the kit prints: a BARE interpreter name (the `--python NAME` spelling) is group two -
the status and on warnings print `Read the first word of every listed line: if it is not
the interpreter you installed, remove the line`, because a line whose first word is another
program (a shell included: `/bin/sh -s WRAPPER ...` runs what stdin says, on and off) is
listed as refused although that program still runs. The interpreter's NAME is otherwise not
judged: the preview trusts the first word to be the interpreter the kit printed. The command must need no shell at all
(a whitelist of plain ASCII characters: letters, digits, `-_.+/=,:` and space - a tab or a
non-ASCII letter is shell), name the wrapper by an absolute path of at most 512 characters,
carry an absolute `--root` serving this root, and the whole `command=` is at most
`AUTHORIZED_KEY_COMMAND_MAX` (8192) characters - judged at that length before any token work,
because Python 3.10's `shlex` is quadratic in one long word. Neither this kit nor the wrapper
bounds how many `--project` flags a line may carry, so a line the kit printed with very many
projects can be longer than that bound: it is read as `over-long` (group two), its tokens are
not read, and the wrapper serves it as printed - it is neither refused nor cut off unnamed.
Group one means **not
served once on**, not served today: a wrapper file that is not executable, a relative
`--endpoint` or an ill-formed project name serve nothing now and are still group one, said
as refused for another reason - and a BOUND line refused for one of those reasons is group
one too (it is not served once on), while a bound line naming a WELL-FORMED project that
does not exist is served exactly as a bound line and is in no group. Parsing as unbound is
the ordinary group-one case; refused-before-the-setting is the other.
**may be refused** - every OTHER line that has a `command=` at all:
any other wrapper or root, shell syntax (`cd KIT && ...`, `2>/dev/null`, `; true`, `&`, `#`, a
glob, an assignment, `/bin/sh -c`, quotes), a relative or `$HOME` path, a `command=` longer
than `AUTHORIZED_KEY_COMMAND_MAX` characters (whose tokens the listing did not read - an
`over-long` line), and lines that run another program - not decided here, with whether the
wrapper file names the setting said as a
HINT (the kit opens the file first and judges the open descriptor - a fifo is opened
non-blocking and never read, a symlink is not followed - and reads up to 64 KiB of it, one
listing per command, so once per file per `status` and per `on`; a word in a file is a hint,
not a decision; `wrapper_names_setting` carries it in the listing, in `status` and in `on`);
and lines the wrapper refuses for another reason, refused either way. A line with no
`command=` at all, and a fully BOUND line of this kit that the setting does not touch, are
outside the groups. `status` and `on` PRINT the second group - its count and line
numbers, at most twenty with `may_be_refused_more`, in the JSON and on stderr - so no line that
has a command is cut off unnamed, whatever it runs. It is operator-gated (`--actor` must be
on the deployment operator allowlist) and every flip is recorded in the deployment document's
`bound_keys_only_audit`, with the value it replaced, keeping the last 20 flips; a flip that changes
nothing writes nothing. `off` on a value that is not true or false is a real flip: it writes false,
so the bad value and its warning do not stay in the file.

The setting itself is one key, `bound_keys_only`, in `deployment.private.json`; absent or false is
off, so an installation that configures nothing behaves as it did in the ordinary case, and a fresh
install and one that turned the setting back off read identically. The reader reads at most the
first 1 MiB of that file and refuses a larger one, in the forced command and in `admin.py` alike:
the file is read on every connection, so a huge one must not be read whole.

With it on, a line that names no `--project` or no `--principal` is answered on stderr with exit
status 2, the missing part is named, and nothing is run - `ssh -T HOST` on such a key answers
this too. That message, like the non-bool warning, speaks of "the installation setting" and names
neither the settings file's server path nor the value found: stderr reaches the connecting
contributor. The operator's own `admin.py` commands name both. A line that names both is served
exactly as before, and `admin.py authorized-keys`
refuses to print a contributor line that the setting would refuse (`--role operator` still prints
the unrestricted line: a shell is outside this setting). What the setting does not touch: an
unrestricted key, another program's `command=`, a project's rules, and rules 1 and 2.

**What it does not do, said plainly.** A line printed before an upgrade names the wrapper and the
endpoint of the release it was printed from, by absolute path, and on an office installation that
path carries the release. Such a line runs THAT release's wrapper and endpoint against the live
runtime, for as long as that release's directory is there. A release older than bound keys only
knows nothing of the setting; every release from it on refuses an unbound line itself - which is
why the preview reports such a line as **may be refused**, not decided here. **Clean
`authorized_keys` by hand**: remove or reprint every line that points at another release. The
setting closes a forgotten line of the CURRENT kit; it does nothing about an older release's.
`admin.py authorized-keys-list` flags each line that points at a kit other than the installed one
(`other_kit`, `names_release`) and, while the setting is on, it also puts under `attention` every
line of THIS kit and THIS root that names no project or no principal, and its `bound_keys_only`
field says which setting it read. Its `would_be_refused` field names those lines whether the
setting is on or off, so it is the preview before `on`. The setting is decided by what the
wrapper's own command line decides: the wrapper FILE the line runs and its LAST `--root` (its
argparse takes the last when a line names it twice); an `--endpoint` argument that names another
kit's file does not move the line out of this kit's reach. A line that runs another kit's wrapper,
or whose last `--root` is another runtime, or whose command needs the shell or names a relative
path, is not decided by this preview: it is reported in `may_be_refused` (at most twenty numbers
with the count beyond, and `wrapper_names_setting` saying whether its wrapper file carries the
word as a hint read from the first 64 KiB of the open regular file), never as refused by this
setting and never as out of its reach. A named line
the wrapper refuses for another reason (a bad or unknown argument, a binding named twice) is listed
as refused with a sentence saying the setting is not why.

`setup-status` reports the setting: the endpoint's read-only action carries a `bound_keys_only`
block (`enabled` true or false, and `null` with its reason when the setting cannot be read - a
damaged file, a path that is not a regular file, or one that nests too deeply - each with a
sentence). An endpoint older than this kit does not carry the block at all.

**Before an upgrade or a rollback.** The printed lines name the release, so after every upgrade
of an office installation print and install them again (`authorized-keys`), as Migration step 6
says. A kit older than this one does not know the setting at all: rolling back to it silently
stops refusing unbound lines although `bound_keys_only` is still true in
`deployment.private.json`. It reads that file otherwise as before, and when this kit is back the
setting applies again.

**A damaged or unreadable `deployment.private.json` refuses a confined key.** The wrapper cannot
tell whether the setting is on, so it refuses every call of a forced-command key (exit status 2,
saying the installation setting could not be read) until an operator repairs or removes the file;
nothing is run. The operator's own unrestricted key does not run the wrapper and still reaches a
shell, so this can never lock the operator out. A value that is neither true nor false is read as
off with a warning on stderr, as `review-writes` reads such a value for its own switch.

**Three exceptions to "an installation that configures nothing behaves exactly as it did".** All
three are deliberate, and all three are covered by the recovery:

* **A damaged `deployment.private.json` refuses every forced-command key even where the setting
  was never on.** The forced command cannot see whether the setting is on, so it refuses rather
  than serve unbound (a release before this one still answered `setup-status` here). **Recovery:**
  an operator repairs the file, or removes it - a missing file reads as off - and the confined
  keys work again; the operator's own unrestricted key reaches a shell throughout.
* **A line whose `--root` names a regular file is refused** (the wrapper's reader cannot look up
  `deployment.private.json` under a regular file). **Recovery:** correct that line's `--root` to
  the runtime directory and print it again with `admin.py authorized-keys`.
* **A VALID `deployment.private.json` larger than 1 MiB refuses every forced-command key even
  where the setting was never on.** Both readers read at most the first 1 MiB and refuse a larger
  file, because neither can tell whether the setting sits beyond the bound; so a valid but oversized
  file refuses a confined key although `bound_keys_only` was never set. **Recovery:** bring the
  file back under 1 MiB - the kit keeps a damaged audit list aside inside that file, which is the
  only thing in this kit that grows it - and the confined keys work again; the operator's own
  unrestricted key reaches a shell throughout.

### The coordinator rules: who may write which fact, and who may approve

Slices 6 and 7 of [COORDINATORS_PER_PROJECT_DESIGN.md](COORDINATORS_PER_PROJECT_DESIGN.md)
(kittrial-5bb.197), from the decisions recorded on kittrial-5bb.106. Three
**per-installation** rules live in `deployment.private.json`, each absent or false = OFF.
All-off native writes remain compatible. Reader output is additive even with all rules
off: `work` items and `review` include `approval_requires_other_party: false`, and the web
brief's `review` includes `waiting_for_approval` and `approval_requires_other_party`.
The existing waiting text is caller-relative; stdout is not byte-identical to older kits.

| Key | With it ON |
|---|---|
| `lifecycle_authors` | the lifecycle action accepts `implemented`, `tested` and the task's `lifecycle-scope` only from the task's **assignee** (compared exactly) or a listed operator, and `reviewed`, `integrated`, `deployed`, `live-verified`, `enabled`, `live` and a release deploy only from a **listed operator** |
| `independent_approval` | the task's **rule 3**, both halves. (i) `review approve` is refused when the approver is the same **party** as the **contribution's author** or the **task's assignee**. (ii) `reviewed` and `integrated`, and taking the merge slot (`coordination merge-acquire`), are refused unless the **current** contribution carries a validated `approve` record from a party other than its author and the task's assignee; an approval of an **older** (superseded) contribution does not count for a newer one |
| `coordinator_writes` | `review approve` and `coordination merge-acquire` (taking the merge slot) are refused unless the actor is a listed actor of the project. Workers still contribute, respond, recommend and request changes |

**One rule for "listed" (item 3a).** A listed actor is an actor on the **installation's**
operator allowlist, or an actor whose **principal** (the project's session-registry `owners`
map, slice 2) is the principal of an actor on that list. There is no per-project operator
list: the design gives none, because rules 1 and 2 confine a listed name to the projects of
its principal's key, so one installation list serves every project. The same one rule is
applied by `review_workflow.listed_operator_actor` and by `lifecycle.py`, so an unlisted
actor of a listed operator's principal may approve, take the slot and record an
operator-only lifecycle fact alike. Names match by whole name and case.

**What this cannot tell apart.** The comparison above is attribution, not authentication. Two
actors are one party when their known principals are equal **or** their normalised names
are equal (case-folded, a `/`-namespace suffix dropped). A spelling variant of the author
or assignee is refused even if only that author or assignee is bound. Ownership lookup
uses exact actor keys: a differently cased spelling of **another** actor of the same
principal can evade that lookup and read as a distinct name. Bound keys and principals
are the answer; a caller must not be able to invent another spelling. Conversely,
different principals whose names fold together are refused as one party: `Dana`/`dana`,
`erin/laptop`/`erin`, and `team/alice`/`team/bob`. Different unowned names still cannot be linked to a
person; a principal identifies a lane, not necessarily a person. The lifecycle **assignee**
is compared exactly, never folded. The reviewer
recommendation route keeps its own person rule.

**A recommendation written on the host, under a person's id.** Only somebody running `bd` on
the host can add a review-recommendation record directly; it is stored as an ordinary comment
on the task whose text starts `Kind: review-recommendation-v1`. Its author is whatever the
record carries, so a record written under a person's account id counts as that person's
recommendation: while it stands, the web service refuses (409, `detail.recommended_by`) that
person's own recommendation of the same contribution and every recommendation by their
agents, and the record cannot be withdrawn. **To see it:** `brief TASK --json` (or
`review TASK`) lists it in `review.recommendations` with its `author`, and the same read's
`review.recommendation_keys` carries that author beside the record's `operation_id`; `work`
marks the row's `recommended_by` with that name, and the comment itself is in `history TASK`
and `comments list TASK`, where its text names its `summary` and `operation_id`. **What
clears it:** the same as any recommendation — a `request-changes` or `approve` on that
contribution written afterwards, or a new contribution (a revision), makes it lapse, and the
person may then recommend again. There is no operation that voids a recommendation; if it
must stop counting sooner, the reviewer asks for changes instead.

**Assignment trust.** `lifecycle_authors` trusts the **current assignee** for implemented,
tested and scope. Assignment itself is unrestricted by this rule: a worker can assign a
task to itself, just as it can claim one. This does not permit that worker to record
reviewed or integrated. Assignment provenance and historical reader trust require a
separate design; the raw lifecycle-write guard protects new writes, without authenticating
all historical facts or repairing them.

**How to turn the rules on, in order.** They bind only where the caller's identity is the
server's fact, not the caller's word. **Over an UNBOUND key the rules attribute but do not
authenticate anybody**: any caller may send a listed name, so turn on `bound_keys_only`
(kittrial-5bb.196) and give each coordinator a key bound to its principal first; then read
`admin.py lifecycle-authors PROJECT` and turn `lifecycle_authors` on from that evidence; then
`independent_approval`; and `coordinator_writes` where only coordinators should approve or
merge. A rule turned on for a project whose keys are unbound is a report, not a boundary.

```sh
python3 admin.py coordinator-rules status --actor OPERATOR
python3 admin.py coordinator-rules on  --rule lifecycle_authors --actor OPERATOR
python3 admin.py coordinator-rules off --rule coordinator_writes --actor OPERATOR
python3 admin.py lifecycle-authors PROJECT          # read-only preview of part (a)
```

**Turn `lifecycle_authors` on from evidence, not from hope.** Read
`admin.py lifecycle-authors PROJECT` first: it writes nothing, reads the project's own
export with the reader every other lifecycle read uses, and prints, for every recorded
trusted fact, the actor who recorded it and whether the rule would allow it
(`counts.would_be_refused` and `counts.tasks_with_would_be_refused`; at most
`task_limit` tasks are listed and `truncated` says when there are more). **While a rule is
OFF no authority refusal or rule warning is added to a valid write**. Native effects remain
compatible with an installation that never configured the rules. Additive reader fields
are present even all-off: `work` items and `review` have `approval_requires_other_party: false`;
the web brief's `review` has `waiting_for_approval` and `approval_requires_other_party`.
Caller-relative waiting text can also change JSON/stdout. The read-only report is a preview. A fact
that an unlisted actor recorded while the rule was off is not rewritten and still reads as
recorded: nothing is migrated, and the rule applies to the next write.

**The approval rules refuse before any native write** and name the rule and the setting in
the sentence, so nothing is recorded and the retry is the same operation. An already-written
record keeps reading as it did: nothing is migrated. The project's session registry is read
for these authority decisions:

* `coordinator_writes`: approve or merge-acquire by an actor not named directly on the
  operator list needs the registry's listed-principal comparison.
* `lifecycle_authors`: the exact assignee's implemented/tested/scope and a directly listed
  operator need no registry. Other actors need it to establish listed-principal authority.
* `independent_approval`: every new approve and every reviewed/integrated/merge-acquire
  checks ownership before trusting independent approval, even for a listed operator.

When needed, an unreadable registry refuses the write before any effect, naming the
setting and its recovery command. The endpoint marks these and ordinary rule refusals
as `refused: coordinator-rule`; the web response puts the sentence in `error.message`,
as well as the diagnostic detail. An older endpoint without the marker can still give
the web service a generic message with its refusal in the detail. A missing registry or a valid registry without owners
uses names; damaged JSON and permission errors do not. With the rules off these writes do
not consult the registry. Reads remain available with name comparison when ownership is
unavailable; `work`, `brief` and `review` may consult it for advisory caller-relative text.
Contributing does not need this registry comparison.

**`work` and `brief` say what a contribution is waiting for.** While a contribution is
`awaiting-review`, both carry one sentence (`waiting_for_approval`) saying it waits for an
approval from another party **only to the author or assignee, when independent_approval is
on**. Other callers, including named reviewers, see the next-move explanation from the
same decision as `whose_move`. With the rule off, that explanation is used for everyone.
The web brief recomputes this bounded field for its authenticated caller, rather than
showing the service reader's explanation.

**Where the rules are enforced.** `independent_approval` and `coordinator_writes` are host
(endpoint/SSH) settings for the review write path, and between them they cover `reviewed`,
`integrated` and the merge slot. The **web route** has its own authority model
([WEB_COORDINATOR_DESIGN.md](WEB_COORDINATOR_DESIGN.md)), and under `coordinator_writes`
that model decides, not the list: a signed-in **owner** of the project, a **coordinator by
role**, or a personal **agent with the project's coordinator grant** approves through it,
because the endpoint reads that authority again from the web service's live state for
every such request and never goes by a name the caller sends. An agent without the grant
is refused there. `independent_approval` applies to the web route as well: an
owner approving their **own** web contribution is refused, and the refusal names the setting.
The web service's separate `approval_by_another_party` rule also treats a person's agents
and worker credentials in that project as that person's party, including own-agent work.
A superuser's authority does not make their own party independent. Neither authority
allows an ordinary caller to forge a web approval descriptor on the endpoint.
The merge slot is not on the web route and stays with listed actors.

**Recovery.** A rule is turned off by the same command (`... off --rule NAME`), effective
from the next request: the endpoint reads the file on every request. Removing the key
altogether is the same as off; `off` on a value that is not a boolean **writes false** rather
than leaving the bad value in place. A value that is neither true nor false is read as OFF
with a warning on stderr that shows the value escaped and bounded, as `review-writes` reads
such a value for its own switch. The flips are audited under this installation's
`coordinator_rules_audit` list in `deployment.private.json` (who, when, which rule, which
action, the value replaced; the last 20 are kept), written under the same
`.review-writes.lock` as the other deployment switches; `status` bounds every hand-edited
audit field it prints.

**What of rule 3 is built.** All of it: the self-approval half (the author and the assignee,
by party) and the second refusal (`reviewed` and `integrated`, and the merge slot, need
another party's approval of the **current** contribution). What remains outside the code is
the limit above: over an unbound key this is attribution, not authentication.

A task with **no contribution** cannot satisfy independent approval for reviewed,
integrated or taking the slot. A sole coordinator cannot pass their own commit: another
listed operator or an authorized web approver from another party must approve it. An
operator may instead explicitly decide to turn the rule off for that release, using the
audited recovery command above. Private review evidence is evidence, not authority to
bypass this decision.


### sshd settings the boundary needs

The forced command closes what the key can run; two sshd settings decide what the client can
put into the session *before* it runs:

* `PermitUserEnvironment no` (the default). With `yes`, a client can send environment
  variables through its own `~/.ssh/environment` or `SetEnv`.
* No `AcceptEnv` beyond locale variables: `AcceptEnv LANG LC_*`. With `AcceptEnv *`, a client
  `SetEnv LD_PRELOAD=...` or `SetEnv BASH_ENV=...` reaches the service account: `LD_PRELOAD`
  loads a library into the shell and the interpreter, and `BASH_ENV` runs a script in the
  shell - both act before any kit code executes, so the wrapper cannot close them. (The
  printed line starts the interpreter with `-E -s`, so a forwarded `PYTHONPATH` no longer
  runs a module there.) The
  wrapper does close the endpoint's own process: it execs the endpoint with a minimal,
  explicit environment (`PATH`, `HOME`, `LANG`/`LC_*`, and the variables the kit sets for the
  endpoint itself - none today), so a forwarded `PYTHONPATH`, `BASH_ENV`, `ENV`, `LD_PRELOAD`
  or `SSH_ORIGINAL_COMMAND` is not inherited there.

Check the effective configuration rather than the file (the running config may come from an
included file or a default):

```sh
sshd -T | grep -Ei 'permituserenvironment|acceptenv'
```

`permituserenvironment no` and an `acceptenv` line limited to `LANG`/`LC_*` (or no
`acceptenv` line at all) are what the confined setup assumes. The key line needs OpenSSH 7.2
or later on the server: an older sshd does not know `restrict` and refuses the key (it fails
closed). `restrict` in the key options
separately closes the user rc file (`~/.ssh/rc`), which sshd would otherwise run for the
session.

### What the options close

The contributor line carries the sshd options beside the forced command:

| Option | What it closes |
| --- | --- |
| `restrict` | pty, port/agent/X11 forwarding and the user rc file (`~/.ssh/rc`) in one word, and any capability a later OpenSSH adds is off until this list is edited |
| `no-pty` | no interactive terminal, so the key cannot type at a shell prompt |
| `no-port-forwarding` | no `-L`/`-R` port forwarding through the service account |
| `no-agent-forwarding` | the key cannot use its agent on the host to reach other accounts |
| `no-X11-forwarding` | no X11 channel |

### The client must know

The forced command refuses the `--root` an ordinary command line carries, so the
contributor whose key is confined sets `"forced_command": true` in their
`client.local.json`; the client then sends only the endpoint path. The `endpoint` value
there must be exactly the path printed in the entry (the helper prints both together, so
copy them as a pair); `root` must still be present, but the wrapper's fixed root wins, so a
stale value there can never move the endpoint to another runtime. Without
`"forced_command": true` the connection is refused, loudly, with nothing run. Absent or
`false` leaves today's command line byte-identical, so no existing client changes behaviour
until it opts in.

```json
{"host": "beads-team", "endpoint": "/home/beads/beads-team-kit/endpoint.py",
 "root": "/home/beads/beads-runtime", "forced_command": true}
```

One onboarding command changes: the bare `ssh beads-team python3 worker.py ... start` form
runs another program and is refused by a confined key. Register through the endpoint
instead (`python client.py --config client.local.json --project example -- session register
--name cline`), or keep a separate, deliberately unrestricted onboarding key for whoever
provisions workers.

### Migration for an existing deployment

Confining a key and setting that contributor's client flag are a coupled pair: the two change
together, per contributor. A confined entry without `"forced_command": true` makes the client
send a `--root` the wrapper refuses; `"forced_command": true` without the confined entry makes
the account shell try to execute the endpoint path as a command, which fails with
`Permission denied` (status 126) on every request. Neither half is documented as safe on its
own.

1. Keep one unrestricted operator key (the operator line the helper prints) for `admin.py`
   and the host commands; do not confine it.
2. For each contributor key, replace any existing unrestricted entry for that key with its
   confined line. sshd uses the first matching line, so a second entry is not a migration.
   Keep the session you edit `authorized_keys` in open, and verify the operator key in a
   second session before closing the one used to edit `authorized_keys`: a bad edit would
   otherwise lock out the only way back in.
3. Have each contributor add `"forced_command": true` to their `client.local.json` at the same
   time as their entry changes, then confirm `python client.py --config client.local.json
   --project example --actor <actor> -- ready --json` succeeds and that `ssh beads-team
   /path/admin.py --help` is refused for that key.
4. Rollback is per key: remove the `command=` entry (and the `"forced_command"` key) and the
   previous behaviour returns. Nothing in the runtime or the tracker changes.

Nothing here changes a live deployment by itself: the coordinator rolls it out with the
owner.

## Operator commands

**The read cache behind `work` and `wait` (kittrial-5bb.339).** A `work` or `wait` read on a project with Dolt server coordinates serves the previously parsed export from `.read-cache/` under the project when the tracker's HEAD hash has not moved, and re-exports when it has: one file holding the format version, the key and the rows, replaced by a single rename, mode 0600. Every kit write commits, so a write is visible to the next read by construction. The generation key is the COMMITTED HEAD: a change made outside the kit by direct SQL - an operator's `UPDATE` without a commit - does not move it and is not seen until the next kit write commits it (the kit's own working-set-over-SQL writer, `DOLT_BACKUP('restore')`, replaces the database and follows its HEAD).

A few coordination actions are host shell commands rather than contributor-client
actions. Run them as the service account on the coordination host; the client and
the endpoint do not expose them, and a worker or agent lane must not be asked to
run them. Their payload schemas and full semantics are in [native requirement
commands](REQUIREMENTS_INTEGRATION.md) (`requirement-*`) and [malformed structured
history](#malformed-structured-history) (`void-record`).

| Command | Purpose | Authority it needs |
| --- | --- | --- |
| `requirement-apply PROJECT --actor ACTOR --file record.json` | write an accepted requirement revision, or move an accepted record back to draft | the payload's `acceptance` object (named owners/approvers, policy, decision id, evidence) and the deployment operator allowlist |
| `requirement-backfill PROJECT --actor ACTOR --file backfill.json` | add the controlled requirement type/state labels to records created before this route | an `evidence` pointer for an entry that becomes `accepted`, and the deployment operator allowlist |
| `requirement-reconcile PROJECT --operation-id ID --actor ACTOR --disposition ...` | finish a requirement operation whose real write was uncertain | the deployment operator allowlist, checked before the receipt is read; then confirmation of the native record state |
| `reference-apply PROJECT --actor OPERATOR --file acceptance.json` | accept a reference catalog entry: the payload names the newest draft `revision` and its `record_sha256`, and the command writes the next revision as accepted, after the F3 evidence (`operation: "draft"` with full content writes a direct accepted revision 1). An entry whose authority is an attestation is accepted only under the [extra rules below](#attested-reference-entries) | the deployment operator allowlist, checked before any write, and F3 evidence (`acceptance`: owners, approvers, policy, decision id, evidence) |
| `reference-apply PROJECT --actor OPERATOR --file batch.json` | accept a batch of reference entries under one F3 decision: the payload has `items` of `{key, revision, record_sha256}` (each the newest draft reviewed) in place of the single entry's fields. It behaves exactly as the `capability-apply` batch below: one receipt per item keyed `(operation_id, key)`, `accepted`, `already-accepted`, `refused` or `uncertain` per item, a refused item does not stop the others, the coordination lock is taken per item, at most 100 items, and re-running the same batch resumes it. Read the totals, not the exit code: see the `capability-apply` row | the deployment operator allowlist, checked before any write, and F3 evidence |
| `reference-reconcile PROJECT --operation-id ID --actor ACTOR --reason TEXT --disposition ...` | finish a reference operation whose real write was uncertain; `complete` needs `--issue-id` and refuses an anchor that has no live revision record, because its propose stopped or every record it held is voided (re-run the original `ref propose` with its `operation_id` first; if that payload is lost, use `anchor-release`) | the deployment operator allowlist, checked before the receipt is read; then confirmation of the native record state |
| `capability-apply PROJECT --actor OPERATOR --file batch.json` | accept a batch of capabilities under one F3 decision: `items` of `{key, revision, record_sha256}` (each the newest draft reviewed). The command writes one acceptance record and one receipt per item, keyed `(operation_id, key)`, in list order. It reports `accepted`, `already-accepted`, `refused` or `uncertain` per item; an uncertain item stops the batch, and re-running the same batch resumes it. The command exits 0 when the batch ran, even if items were refused, so read the totals it prints: `accepted`, `refused`, `stopped` (an uncertain write stopped the batch) and `complete`, which is true only when every item was accepted. A changed list needs a new `operation_id`. The coordination lock is taken per item and released between items, with a 50 ms pause while it is free, so writers that do not need the deployment interface mutex wait behind at most one item. Participating record mutations also need that mutex, which is held for the batch and returns 503 busy at its acquisition bound; each item re-checks its `revision` and `record_sha256` under its own hold. An item takes about 3 seconds (two reads and four writes), so 100 items take 5 to 6 minutes: prefer batches of about 20. `operation: "draft"` with full content writes a direct accepted revision 1 | the deployment operator allowlist, checked before any write, and F3 evidence |
| `capability-retire PROJECT --actor OPERATOR --file retire.json` | supersede the newest live accepted revision of a key by a `successor` key, with evidence. The successor must exist, and a cycle is refused. A retired key refuses `revise` and acceptance. This is the only route that withdraws an accepted entry: the design has no demotion, so an accepted revision is never weakened or withdrawn in place (design section 4) | the deployment operator allowlist and F3 evidence |
| `capability-alias-reject PROJECT --actor OPERATOR --file reject.json` | reject a pending alias (`{schema_version, key, alias, reason}`); lookup then ignores it | the deployment operator allowlist |
| `capability-alias-propose PROJECT --actor OPERATOR --file alias.json` | propose an alias as a verified operator (`{schema_version, key, alias, evidence?}`). This is the only route that writes `identity: verified`; `capability propose-alias` through the endpoint always writes `unverified`, even for an operator's actor name | the deployment operator allowlist |
| `capability-verify PROJECT --actor ACTOR --file payloads.json` | record capability checks as **verified**. The file is what `capability check --repo . --payloads payloads.json` wrote at the commit being verified (one payload, or `{schema_version, items}` of up to 500). Each item is one capability and takes the coordination lock on its own; the result is `recorded`, `already-recorded` or `refused` per item, and re-running the file is safe. This is the only route that writes a verified check: `capability check --record` through the endpoint always writes an unverified report | the deployment operator allowlist or the `verifiers` list, both checked before any read |
| `operators list\|add\|remove [ACTOR] [--actor OPERATOR] [--reason TEXT] [--confirm-revoke] [--all-revoked]` | manage the deployment operator allowlist: who may run the operator-gated host commands. `add` refuses an HTTP account or agent id. `remove` needs `--confirm-revoke` and first names the voids, proposal dispositions and settings that change (capped at 5; `--all-revoked` names all). Every real change is recorded in `<runtime>/authority-changes.audit.json`, with `--actor`/`--reason` when they are given (see [the audited list changes](#the-operator-and-verifier-list-changes-are-audited)) | shell access to the coordination host; `deployment.private.json` is the only authority source |
| `verifiers list\|add\|remove [ACTOR] [--actor OPERATOR] [--reason TEXT] [--confirm-revoke]` | manage the deployment `verifiers` list: actors, other than operators, whose `capability-verify` records readers count as verified. The list is empty by default and grants nothing else. `remove` needs `--confirm-revoke`; the refusal names the capabilities whose verification would change. Every real change is recorded like `operators` (see [the audited list changes](#the-operator-and-verifier-list-changes-are-audited)) | shell access to the coordination host; `deployment.private.json` is the only authority source |
| `authority-changes` | read-only: the recorded changes of the operator and verifier lists - which list, the actor added or removed, the change, when, and the recorded `--actor`/`--reason` (`null` when the caller gave neither) | none: read-only |
| `review-writes status\|on\|off --actor OPERATOR` | read or set the per-installation switch that allows **writing** the new review-workflow record shapes (`withdraw`, `request-review`, `resolve-item`, `decline-review`, `attest`, `hold`, `release-hold`, an item `severity`, a request-changes `summary`, a bundle task-file `attachment`). Readers in this kit understand those shapes either way; with the switch off (the default) a write of one is refused before any native write. See [Review-workflow write switch](#review-workflow-write-switch) | the deployment operator allowlist, checked before any write; `deployment.private.json` is the only source (there is no environment fallback) |
| `attest-delivery PROJECT --actor VERIFIER --task TASK --bundle FILE --reason TEXT [--verdict verified\|failed\|unknown] [--contribution ID] [--commit SHA] [--base-commit SHA] [--method TEXT] [--operation-id ID]` | a listed verifier's **host** observation of a delivered bundle (kittrial-5bb.10 item 5): authorizes the caller first, then reads the LOCAL bundle file (never following a symlink, requiring a regular git bundle within a stated 2 GiB limit and the bundle signature before hashing, hashing in blocks and bounding `git` with a 60-second timeout), computes its byte count and SHA-256, lists the refs the bundle advertises with `git bundle list-heads`, takes the observed commit from those heads (or `--commit`), and writes the `attest` record from those values, naming the current contribution (or `--contribution`) and the declared base. It never contacts a remote, so it refuses a `remote` delivery. The review kit's `attest` operation itself reads no bundle, computes no hash and runs no git, so this is what makes the observation real. A `verified` record must match the declared delivery exactly; an unreachable remote is recorded as `unknown` on the host review transport. Writing needs the review-writes switch on. `attest`, `hold` and `release-hold` are **host-only**: the web route refuses them with a sentence | the deployment operator allowlist or the `verifiers` list, and never the contribution's author, the task's assignee or a party of either (the party map is read whatever the coordinator rules say; unreadable, names are compared and the answer says parties could not be compared); the review-writes switch for the write |
| `checkpoint-provenance-writes status\|on\|off --actor OPERATOR` | read or set the per-installation switch that allows **writing** checkpoint provenance and direction dispositions (acknowledge, resolve, supersede). Readers in this kit understand them either way; with the switch off (the default) a checkpoint that asks for them is refused before any native write. See [Checkpoint provenance write switch](#checkpoint-provenance-write-switch) | the deployment operator allowlist, checked before any write; `deployment.private.json` is the only source |
| `bound-keys-only status\|on\|off --actor OPERATOR [--file AUTHORIZED_KEYS]` | read or set the per-installation setting that **accepts bound keys only**: with it on, the forced command of an `authorized_keys` line refuses a line that names no project or no principal, and `setup-status` reports it. `status` and `on` report `would_be_refused` (the lines of this kit and this root the setting refuses, or would refuse while it is off) and `may_be_refused` with `may_be_refused_more` (the `command=` lines this preview does not decide, at most twenty named), read from `--file` or `~/.ssh/authorized_keys`; `on --without-preview` turns the setting on past the refusal an unreadable or partly-inspected keys file raises. Off is the default and the absent key, so an installation that configures nothing behaves as before. See [Accept bound keys only](#accept-bound-keys-only) | the deployment operator allowlist, checked before any write; `deployment.private.json` is the only source |
| `coordinator-rules status\|on\|off [--rule lifecycle_authors\|independent_approval\|coordinator_writes] --actor OPERATOR` | read or set the three per-installation rules of the coordinators design, slices 6 and 7 (kittrial-5bb.197): who may record which lifecycle fact, that nobody passes their own work, and that approval and the merge slot belong to a listed actor of the project. `status` reports **all three**; `--rule` names the one `on`/`off` flips and is required for `on`/`off` (given at most once). Off is the default and the absent key; native writes stay compatible. All-off reader output adds `approval_requires_other_party: false` to `work` items and `review`, and `waiting_for_approval` and `approval_requires_other_party` to the web brief's `review`; waiting text is caller-relative. See [The coordinator rules](#the-coordinator-rules-who-may-write-which-fact-and-who-may-approve) | the deployment operator allowlist, checked before any write; `deployment.private.json` is the only source (there is no environment fallback) |
| `lifecycle-authors PROJECT [--limit N]` | read-only: for every recorded trusted lifecycle fact of the project, the actor who recorded it, whether the `lifecycle_authors` rule would allow it (`allowed`, `would_be_refused`, `reason`) and the totals (`counts.would_be_refused`), plus whether the setting is currently on. Run it **before** turning `lifecycle_authors` on. It writes nothing and takes no `--actor`: shell access to the service account is already authority over the installation. At most `--limit` tasks (default 200) are listed and `truncated` says when there are more | none: read-only |
| `proposal-review PROJECT --actor OPERATOR --file review.json` | record a coordinator disposition on a requirement proposal. The payload is `{schema_version, operation_id, key, previous, proposal_sha256, to_state, ...}`: `previous` is the `disposition_comment_id` and `proposal_sha256` the `sha256` that `proposal get` returned, so a stale read is refused before any write. `to_state` is `under-review` (the claim), `rejected` (with `reason`), `duplicate-of` (with `duplicate_of`), `needs-info` (with `question`), `escalated-to-owner` (with `escalation: {question, owner_identity, due_by}`) or `incorporated` (with `incorporation`, checked against the requirement record) | the deployment operator allowlist, checked before any read; the actor must be mapped to a person and must not be the submitter |
| `proposal-decide PROJECT --actor OPERATOR --file decision.json` | record the owner decision on an escalated proposal: `to_state` `approved` or `rejected` (with `reason`), and `decision: {decision_id}` naming an existing native decision issue. Never a requirement id | the allowlist; the decider must be a different person than the escalator and must not be the submitter |
| `proposal-settings PROJECT --actor OPERATOR [--map-actor ACTOR --to IDENTITY] [--namespace NAME --to IDENTITY] [--unmap-actor ACTOR] [--unmap-namespace NAME] [--add-decider IDENTITY] [--remove-decider IDENTITY]` | with no change, print the contribution settings; otherwise write the next settings record, composed from the current one and bound to its hash | the allowlist |
| `proposal-http-records PROJECT [--after UTC] [--before UTC]` | list the proposal revisions and dispositions whose native author has an HTTP account or agent id shape, with the tracker's creation time. Run it after upgrading to the kit that reserves those shapes and after rolling a rollback forward ([HTTP deployment](HTTP_DEPLOYMENT.md#requirement-proposals)) | none: read-only, no lock, no `--actor` |
| `proposal-reconcile PROJECT --operation-id ID ...` | finish a proposal submit, revise or disposition whose write was uncertain | the deployment operator allowlist, checked before the receipt is read; then confirmation of the native record state |
| `capability-reconcile PROJECT --operation-id ID ...` | finish a capability operation whose write was uncertain (for a batch item, the id is `OPERATION_ID/KEY`). A transient native failure can leave a `pending` receipt with no native row behind it, and the same `operation_id` is then refused until it is cleared: run `capability-reconcile --disposition released`, then retry the original command | the deployment operator allowlist, checked before the receipt is read; then confirmation of the native record state |
| `record-reconcile PROJECT --kind requirement\|reference\|capability\|proposal ...` | the same reconcile for any record kind | as above |
| `reconcile-request PROJECT --request-id ID --actor OPERATOR --reason TEXT --disposition ...` | resolve a stuck coordination request receipt ([operational workflow](OPERATIONAL_WORKFLOW.md)) | the deployment operator allowlist, checked first; then its own actor-binding rules (`--any-actor`) |
| `finish-project PROJECT` | complete a project creation that `add-project` or the web interface started and that stopped half way, when the project was initialized: settings, backup target, merge slot and a backup, each safe to repeat. It prints the creation record. See [HTTP deployment](HTTP_DEPLOYMENT.md#creating-a-project-from-the-web-interface) | whoever runs commands on the host |
| `project-creations [--attention] [--usage]` | list the creation records in `project-creations/` as JSON; `--attention` lists only the ones that are running or that an operator must finish or remove, each with its command; `--usage` prints the number of project databases on the server and its limit | whoever runs commands on the host |
| `project-creations --set-server-limit N --actor OPERATOR` | set the most project databases this server may hold (default 20); see [The cost of many projects on one server](#the-cost-of-many-projects-on-one-server) | a listed operator |
| `remove-creation PROJECT --actor OPERATOR --reason TEXT` | remove a project creation that `add-project` or the web interface did not finish. Refuses a finished project, a name with no creation record and a running creation. An incomplete one is retired (nothing deleted, the name stays retired); a stalled one, for which nothing was made, loses only its record and its name is free. A record that cannot be read (`damaged`) is only set aside, as `project-creations/PROJECT.json.damaged-<UTC stamp>`; nothing else is touched | a listed operator |
| `retire-project PROJECT --actor OPERATOR --reason TEXT [--force]` | retire a partial or drill project: move `projects/PROJECT` to `retired/PROJECT-<UTC stamp>`. Nothing is deleted; see [Retiring a project](#retiring-a-project) | the deployment operator allowlist, checked first |
| `backup-schedule --note TEXT --actor OPERATOR` / `backup-schedule --clear --actor OPERATOR` | record, as an operator, that this runtime's backups are scheduled elsewhere, so the project set-up backup step reads done when no enabled systemd timer covers it (see [Set-up steps](HTTP_DEPLOYMENT.md#set-up-steps)). `--note` is one line of at most 300 characters with no control or format character; `--clear` removes the note and takes no `--note`. The statement is about the whole runtime, never expires, and the server does not check it, so the page shows the operator's words, who recorded them and when. Every set and clear is appended (who, when, which) to `backups/backup-schedule-log.jsonl`, bounded to the newest 100 entries; the note itself is only the current statement. Some installation paths (an interpreter or kit path holding a `$`, a quote, a backslash or a control character) get no systemd unit line at all: the operator is told so, with the reason, instead of a line | a listed operator, checked before any write |
| `reference-misses-clear PROJECT` | delete the project's [reference lookup-miss log](#the-reference-lookup-miss-log). Same behaviour and output as `capability-misses-clear`, on `.reference-misses.json`, `.reference-misses.json.tmp` and `.reference-misses.lock` | none beyond the service account: it deletes telemetry only |
| `capability-misses-clear PROJECT` | delete the project's [capability lookup-miss log](#the-capability-lookup-miss-log). It prints what was removed (`finds`, `misses`, `phrases`), and in `repaired` any symlink, directory or unopenable lock file it removed from the three miss-log names (never following a link). It writes nothing to the tracker, takes no coordination lock and calls no `bd` | none beyond the service account: it deletes telemetry only, so there is no allowlist check and no `--actor` |
| `void-record PROJECT --actor OPERATOR --file void.json` | void a malformed or stale contribution-review record, or a malformed, foreign or conflicting reference or capability record ([below](#reference-and-capability-records)) | the deployment operator allowlist (`operators` in `deployment.private.json`) |
| `anchor-release PROJECT --kind reference\|capability --issue-id ID --actor OPERATOR --reason TEXT` | close a reference or capability anchor that holds no record and free its key, when the propose that created it cannot be re-run ([orphan anchors](#orphan-anchors)). With `--duplicate` (and, for an anchor that carries acceptance evidence, `--set-aside-evidence`) it releases a named anchor of a [duplicated key](#a-duplicated-record-key) although it holds well-formed records | the deployment operator allowlist, checked before any read |
| `handoff PROJECT --actor ACTOR --file handoff.json` | transfer a claim when the current owner cannot act | an owner decision/evidence pointer in the payload's `approval` |
| `set-guidance PROJECT --actor OPERATOR --file FILE` | install the project's [standing guidance](#standing-guidance) text (bounded plain text, 8000 bytes) and its audit record. A set with the same text repairs a missing or mismatched audit record (`repaired: true`) | the deployment operator allowlist, checked before any write |
| `guidance-status PROJECT --actor OPERATOR` | print who has acknowledged which guidance version, with the current text, the previous text, the history, `up_to_date`, `behind` and `stale`, and who cleared the guidance, when and which version (`clear_record`, `clears`) (the authoritative read; the endpoint's `guidance status` shows no guidance text) | the deployment operator allowlist |
| `clear-guidance PROJECT --actor OPERATOR` | remove `GUIDANCE.md` and `.guidance.json` and write the local `.guidance-clear.json` record (who, when, cleared version; shown by `guidance-status`); guidance then reads `present: false`. A record already there that is not valid is kept as `.guidance-clear.json.invalid.<UTC time>`, and the command says so. A symlinked `GUIDANCE.md` is refused and needs a manual delete | the deployment operator allowlist |
| `compact-guidance-acks PROJECT --actor OPERATOR` | drop acknowledgements for versions other than the current and previous one; the record keeps `acks_compacted_by`/`acks_compacted_at` (also kept across later sets) as the audit trail | the deployment operator allowlist |
| `adopt-actor PROJECT ACTOR --principal lane:NAME --actor OPERATOR --reason TEXT [--from lane:OWNER]` | give an existing actor to a principal (a lane) in one project's session registry, so a key bound to that principal may act as it. It refuses a name that appears nowhere in the project, and it refuses to move an actor another principal already owns unless `--from` names that owner. It refuses a name on the operator allowlist that another principal owns in another project, records the change in `<runtime>/actor-adoptions.audit.json` (with `moved` on a move), and writes nothing when the actor already belongs to this principal. See [Bind a key to its principal](#bind-a-key-to-its-principal) | the deployment operator allowlist (the `--actor`), checked before any write |
| `actor-adoptions [PROJECT]` | read the adoption audit: who gave which actor to which principal, when and why | none: read-only |

All five are shell-trusted: access to the service account's shell is the boundary.
`requirement-apply`, `requirement-backfill`, `void-record` and `anchor-release` also
check the deployment operator allowlist (`operators` in `deployment.private.json`), so a
deployment that configures no operators authorizes nobody and an unlisted
`--actor` is refused before any native or journal write. The allowlist is read
strictly: a shell-only `ORCHESTRA_OPERATORS` value that disagrees with the
deployment configuration is refused rather than honoured in one place and
ignored in the other. `operators add/remove/list` maintain that list (see the
removal and restore policy below). Before the `requirement-apply`/
`requirement-backfill` check ships, enrol every actor that accepts requirements
today (starting with `james`) with `admin.py operators add` on each installation
and confirm with `operators list`; an empty or short list is a deploy blocker,
not a warning. Use the identity of the person actually running the command as
`--actor`; the owner decision is named in the payload, never by reusing the
owner's actor.

### A confined coordinator runs the acceptance commands through the endpoint

Slice 3 of [COORDINATORS_PER_PROJECT_DESIGN.md](COORDINATORS_PER_PROJECT_DESIGN.md)
(kittrial-5bb.195). A coordinator that gave up the shell (a key bound to a principal) can run
the acceptance commands it needs without one, when **all** of these hold: the request arrives
over a key bound to a principal, the project's session registry gives the request's actor to
that principal, that actor is on the deployment operator allowlist (for `capability-verify`
the `verifiers` list is enough), and the project is one the key may name.

| Command | The host command it runs |
| --- | --- |
| `coordinator guidance-set --file FILE` | `admin.py set-guidance` |
| `coordinator guidance-clear` | `admin.py clear-guidance` |
| `coordinator guidance-status` | `admin.py guidance-status` (the authoritative read, with the text) |
| `coordinator reference-apply --file FILE` | `admin.py reference-apply` (one entry, or an `items` batch) |
| `coordinator capability-apply --file FILE` | `admin.py capability-apply` |
| `coordinator capability-verify --file FILE` | `admin.py capability-verify` |
| `coordinator proposal-review --file FILE` | `admin.py proposal-review` |
| `coordinator proposal-decide --file FILE` | `admin.py proposal-decide` |
| `coordinator handoff --file FILE` | `admin.py handoff` (the operator's transfer) |
| `coordinator set-onboarding --file FILE` | `admin.py set-onboarding` |

Each runs the same library call with the same payload as its host command, so the payload
schemas in the table above apply unchanged - except where the row below says the route carries
less. `--file` is a local file the client transports with the same attachment transport every
other write uses; the server never reads a path out of the request. `coordinator set-onboarding`
writes the document and answers with `changed` and with `set_by`, which **echoes** the actor the
server chose for the request: the route stores no attribution of its own (a request field called
`set_by` is ignored), so the installation's own log is the only trace of who set the text. A
previous `ONBOARDING.md` that cannot be read as UTF-8 text does not stop the write: it is treated
as changed, replaced, and the answer says so on stderr - the route used to answer a bare
`UnicodeDecodeError` with nothing written, so a damaged document could not be replaced from a
host without a shell (kittrial-5bb.238 item 1). Unlike the host command the route does **not**
probe the text for endpoint paths, because that probe resolves and reads every absolute `*.py`
path the text names - server files read out of the request - and the host
`admin.py set-onboarding` still warns the operator with a shell. A clear with nothing set
(`guidance-clear`) answers `changed: false` and writes nothing, so a retry whose answer was lost
is reconcilable without a shell.

**Which payload operations this surface carries.** `coordinator reference-apply` and
`coordinator capability-apply` carry exactly one payload `operation` value: `accept`, of a
draft that exists. Through this route a record is accepted only after somebody proposed it as a
draft (`ref propose` / `capability propose`), so every accepted record has a recorded proposal
before its acceptance: two steps, both attributed. The route does not check that the proposer and
the accepter differ; the same actor may do both. They do **not** carry
`draft`, the library's direct accepted revision 1, which creates a key that did not exist
already accepted on one party's own word - a per-project coordinator, possibly an agent,
accepting its own brand-new record in one step; a direct revision 1 is created by the
installation operator on the host (`admin.py reference-apply` / `admin.py capability-apply`).
They do **not** carry `retire` either, the only operation that withdraws an accepted entry: that
stays with the installation operator (`admin.py capability-retire`, above) - nor the contributor
operations `propose`/`revise`. `incorporated` is not an entry-apply operation at all: it is a
proposal disposition state, reached with `coordinator proposal-review` and
`coordinator proposal-decide`. Any other operation, in the single payload or anywhere in an
`items` batch, is refused before the library is called and nothing is written; a `draft`
anywhere in a batch refuses the whole batch, so a valid item beside it is not applied either. A
batch item carries no `operation` of its own, whatever the value, `accept` included: the batch
itself is the acceptance. A payload with no `operation` is the one place the two commands
differ, exactly as on the host: `reference-apply` defaults to `accept`, and `capability-apply`
is answered by the library ("operation must be one of ...") - a message that names the
operations the host carries, `retire` included, not the one this route does.

**What stays with the installation operator.** `proposal-settings`, `capability-retire`,
`capability-alias-propose`/`-reject`, `void-record`, `revert-record`, every `*-reconcile`,
`anchor-release`, `remove-creation`, `retire-project`, the backups, the switch commands
(`review-writes`, `checkpoint-provenance-writes`, `bound-keys-only`, `coordinator-rules`) and the operator and
verifier list commands are **not** reachable through this surface, for anybody: they remain
`admin.py` host commands.
The action refuses any name it does not know and names the ones it does.

**How the power is taken away.** The operator list is checked against the name the project's
session registry gives the key's principal, so removing the **actor** from the list
(`admin.py operators remove ACTOR --confirm-revoke`) refuses it at once, with no key change.
Removing the **key** means removing **every** `authorized_keys` line of that principal: a
principal that still has a second line still works, so one line removed is not a revocation.
An unbound key that names a listed actor is still refused by this action (it sends no
`--key-principal`), but, as before, it is not confined and can still write ordinary rows.

**The list is per installation, not per project.** A listed actor is a coordinator in **every**
project where its principal owns that actor name, and a key bound only to a principal (no
`--project`) reaches all of those projects. A confined coordinator therefore needs a key bound
to the projects it may serve (rule 1), not just a listed actor name.

**An installation that configures nothing is unchanged.** The action exists only for a key
bound to a principal: without `--key-principal` - every ordinary host loop and every key that
binds nothing - the endpoint refuses it before it reads a project file, takes a lock or calls
`bd`, and every other action behaves exactly as it did.

### The operator and verifier list changes are audited

`operators add|remove` and `verifiers add|remove` take `--actor OPERATOR` (the operator
making the change) and `--reason TEXT` (at most 400 characters). Every change that really
changes a list appends one entry - time, operator, list, actor, change, reason - to
`<runtime>/authority-changes.audit.json` beside `deployment.private.json` (schema version 1,
mode `0600`, the last `200` entries kept). The entry is written under the same deployment
lock as the list and **before** it, so a crash between the two leaves an entry with no
change rather than a change with no entry. When the cap makes room by dropping the oldest
entry, the change says so on stderr and what it recorded is carried in the baseline (below),
so a name is never lost from the trail. The read-only `authority-changes` command prints the
history; it counts and marks the entries that name no operator, prints the current operator
and verifier lists beside the entries, prints the baseline the trail begins with and any
damaged audit file kept beside the runtime, and replays the trail against the lists, saying
plainly (in the report's `replay.note` and on stderr) when the trail does not lead to the
lists. The recorded `--actor` is a record, not a grant: these commands still check no
allowlist, exactly as before (kittrial-5bb.192).

A call without the flags still works, because the office wrapper `coord.sh` runs the bare
`admin.py --root RT operators add ACTOR`. Such a call still records the change, with
`operator` and/or `reason` `null`, and prints one sentence on stderr naming exactly what to
add: the change is never silent, and the audit never pretends somebody was named. With one of
the two flags given, the sentence names the operator (or the reason) it does have and asks
only for the flag that is missing - a change by a named operator is not called unattributed.
A call that changes nothing (the name is already listed, or a remove of a name that is not
listed) records nothing, prints nothing and exits 0, exactly as the release before this audit.

**The baseline: every new history starts from a known state.** The first change that finds no
baseline in the file writes one beside the entries: a compact record - `at`, `operator`,
`reason` and `lists` - holding the operator and verifier lists exactly as they stood then, read
under the lock and before that change. So a history begins with a baseline when it is started
on an installation from before this kit, and again when a removal starts a fresh history after
a damaged audit. It is carried forward, never cut: when a change needs room in the 200-entry
cap, the entries dropped for room are folded into a fresh baseline first, so a name they
mentioned is still in the trail. (One compact record, not one entry per name: a baseline that
cost an entry for every name it holds could not fit inside a 200-*entry* cap on an installation
that lists many names, and the trail would stop being replayable exactly when it is needed.) The
baseline is what makes the reader's answer usable: a name the list holds that the trail never
mentions is then really a hand edit or a change made by a kit older than the baseline. A
history with no baseline at all - a file written by hand, or by a kit older than this one - is
still read, and the note says the trail is incomplete for these lists and may simply be older
than the lists. When a later change takes a baseline on such a history it says so: it holds the
lists as they stand at that change, not "as they stood when this history began"
(kittrial-5bb.229 finding 6). A list that cannot be read is recorded in the baseline as `null`,
labelled `UNKNOWN` (kittrial-5bb.229 rev-2 item 1): never as an empty list. An empty list there
would read every name the list really holds as one the trail never mentions, for good, and the
baseline's own `reason` says which list it is and that the trail is incomplete for it.

**Reading the answer: a script reads `replay.agrees`.** `authority-changes` exits 0 whether the
trail leads to the lists or not, and also when `deployment.private.json` cannot be read (then
`current_lists` and `replay` are `null` and the warning is on stderr). The JSON says it in
`replay.agrees`: `true` when the trail leads to the lists, `false` when any list this read CAN
compare does not agree, and `null` only when no comparable list mismatches and some list could
not be compared, or when there is no trail yet (no audit file at all: the reader then says there
is no trail yet, prints the lists and warns about nothing). A mismatch is therefore reported
beside an unknown list: `replay.agrees` is `false`, not `null`, when the operators list holds a
name the trail never mentions even though the verifiers list is unreadable now or holds `null`
(UNKNOWN) in the baseline (kittrial-5bb.233 finding 1a), and the note says the mismatch is
reported although the other list could not be compared. `replay.state`
carries the same answer as `agrees`, `mismatch`, `no-trail`, or `incomplete`, and `replay.note` is
the sentence printed on stderr. Never a non-zero exit on a mismatch: every existing installation
would fail otherwise.
When one list ALONE cannot be read, `current_lists` holds `null` for it and the note says the
trail is incomplete for that list - and names it FIRST, before anything about the lists it could
compare - and the comparison this read cannot make is not made; `replay.state` is `incomplete`
and `replay.agrees` is `null` only while no list this read could compare disagrees
(kittrial-5bb.229 findings 2 and rev-2 item 2). The same state is reported when the BASELINE
holds a list as `null` (UNKNOWN), which is what a baseline records for a list that could not be
read when that history began (rev-2 item 1): the trail has no known state to replay that list
from, even after the value is repaired. One rule
covers the audit and the lists both, and it is the same rule as for a damaged audit: for a list
that cannot be read, a **removal** is never refused because of the OTHER list, and only an
**add** is. A removal that would start a new history because the OTHER list cannot be read
proceeds, and the baseline it writes records that other list as `null` (UNKNOWN); an
add that would start one is refused, because a baseline must never hold an empty list for a list
that could not be read (rev-2 item 1). A removal FROM the list whose own value cannot be read is
refused, as before: the kit reads the list it changes strictly, so it can tell whether the name
is really listed at all. The placeholder flags are covered by the same rule: a
removal carrying the literal `--actor OPERATOR`/`--reason TEXT` the printed re-grant commands carry
is not refused - the placeholder is dropped, the entry is recorded without it, and one stderr
sentence says so - while an add carrying them is refused (rev-2 item 3), and that check is made
again under the deployment lock, so a change that removes a real operator named `OPERATOR` at the
same instant can no longer be followed by an add under `--actor OPERATOR` that records a name
nobody lists (kittrial-5bb.233 finding 5). The same re-check closes the REMOVAL side of that race
(revision 2, review item 3.1): a removal that named a real `OPERATOR` when the arguments were read
and finds the name gone when the lock is taken drops it there, so the entry is recorded
unattributed rather than with an operator nobody lists. A removal is never refused for the
placeholder, on either read; the `OPERATOR` list itself is what the check is judged against, for
`verifiers` too, and a listed operator of that name is unaffected.

**What the audit cannot see.** An entry holds no before/after of the list itself, so
`authority-changes` can only replay the trail from its baseline: a name the list holds whose
last recorded change is a remove, a name the trail adds that the list does not hold, and - with
a baseline - a listed name the trail never mentions (a hand edit of `deployment.private.json`,
or a list change made by a kit older than the baseline) are all reported as a trail that does
not lead to the lists, never silently. Nothing else in the kit detects a hand edit.

**Taking a fresh baseline when the old one holds `null` (UNKNOWN).** A history whose baseline
records a list as `null` is incomplete for that list for good, even after the value is repaired
(above). The documented way out is `admin.py --root RUNTIME authority-changes-baseline --actor
OPERATOR --reason TEXT`, run by a configured operator (the deployment operator allowlist, checked
before the lock AND again under it, so an operator revoked in between is not recorded as the one who
took the baseline). It reads the current operator and verifier lists and **refuses**, with a
sentence naming the list, if either cannot be read: recording one as `null` is exactly the state
the command exists to leave behind. It keeps the history it replaces beside the runtime first,
under a dated `authority-changes.audit.json.replaced-<UTC date-time>` name (`.N` if that name is
taken, nothing is deleted), and then writes a FRESH history: no entries, and one baseline of the
lists as they stand now, with the operator and the `--reason` recorded on it under the deployment
lock. A fresh history rather than a new baseline in place, because the old entries describe
changes made BEFORE this snapshot and replaying them on top of it would corrupt the replay. The
command prints the baseline it wrote, the name the old history was kept under and the reader's
verdict; `authority-changes` then answers `agrees` `true` again, and a later hand edit warns
again.

**It is not a way to make a warning go away.** Before it replaces anything, the command runs the
READER's own verdict on the history being replaced. The verdict is recorded as DATA on the new
baseline, in its `rebased_over` field: when the history it replaced was a **mismatch** or was
**damaged**, the field gains one entry saying the state, the moment, the operator who ran the
command, the `.replaced-` name the replaced history was kept under, how many names the trail did not
explain per list, and the first few of those names WHOLE. The JSON field has no character budget:
only the NUMBER of names per list is capped (four per list), so a hostile name cannot bloat the
record, and a name longer than 200 characters is stored as its length instead and says so - for
example `250-character name not shown`. Nothing about the fact is carried in the reason text. Every
later re-base and every cap fold copies the field forward UNCHANGED and appends its own entry when
the history IT replaced was a mismatch or damaged; an `agrees`, `incomplete` or `no-trail` history
appends nothing. The field is bounded: at most the FIRST entry and the newest seven are kept whole,
and `dropped` counts the entries no longer listed, so the oldest re-base over a mismatch or a
damaged file can never be lost and the field can never grow without limit. The reason text still
names the verdict for an operator to read - the state (`agrees`, `incomplete`, `mismatch` or
`DAMAGED`), the names a mismatch left unexplained within a shared 64-character budget (at most the
first eight of each list, then `(+N more)`, and at least one name always named: when even the first
name does not fit, the reason says that name's length and the count instead), and the `.replaced-`
name - but it is only a sentence and may be squeezed freely: the reader reads the FIELD, never the
reason. The same verdict is printed as a `WARNING` on stderr and carried in the command's stdout
under `previous_audit_verdict` (`{"state", "unexplained", "note"}`), beside `previous_audit_kept_as`
naming the kept file (`null` when there was no history yet). When the history being replaced is a
**mismatch** or is **damaged**, the command **refuses**: taking a fresh baseline would leave a
history that no longer says the mismatch happened, or that the old file could not be read. Re-run it
with `--accept-unexplained` - an explicit statement that the operator has looked - to take the
baseline anyway; the recorded field, the stderr `WARNING` and the JSON say so either way. The
`incomplete` state (the `null` baseline the command exists for) and "no history yet" are NOT
refused: they need no flag. A damaged history accepted with the flag is kept as
`.replaced-<UTC date-time>` like any other, and both the reason and the field say it was `DAMAGED`
and why. The `--reason` the operator gives is never truncated; when it cannot fit beside the verdict
the command refuses with the number of characters it has room for - and when the baseline's own
sentence already needs the whole 400 characters, it says `--reason cannot be recorded here` in words
rather than printing a negative bound. A `--reason` holding a newline (or any other line separator)
is refused with one sentence, because the recorded reason is one line. Nothing else in the reason is
special any more: the kit does not parse it, so a `--reason` may hold any words, including
`the history this replaced`.

**What cannot be told, and what it needs.** Two holes need write access to the runtime's files, and
nothing in the kit can close either. A hand edit of a list the history's baseline records as `null`
(UNKNOWN) cannot be compared: `authority-changes-baseline` re-bases that history WITHOUT
`--accept-unexplained` - the `incomplete` state is exactly the case the command exists for - and the
new baseline records the verdict as `incomplete` (in the reason sentence and in no field entry,
because nothing was hidden), so the fresh history says the old one could not be
compared rather than that it agreed. An audit file moved aside by hand - renamed, deleted, or
replaced - reads as no trail: with no entries and no baseline `authority-changes` prints `No trail
yet: no operator or verifier list change has been recorded here` and answers the state `no-trail`
(a file that holds entries but no baseline instead prints `The trail leads to ... but it does not
begin with a baseline`), and `authority-changes-baseline` starts a fresh history with no file to
keep. A hand edit in a list the
baseline DOES record is the one that is detected: it reads as a `mismatch`.

The verdict is not lost at the cap, and it is not carried in a sentence: it is a FIELD. An audit
can hold 200 entries; when the next change needs room, the oldest entries are folded into a fresh
baseline (below), and that folded baseline COPIES FORWARD the replaced baseline's `rebased_over`
field UNCHANGED and APPENDS an entry when the history it replaced was a mismatch or was damaged. A
second `authority-changes-baseline` over such a history copies the field forward the same way, so
re-basing again cannot drop the mismatch the first one recorded, however many re-bases and folds
follow. Nothing squeezes the field: the reason text may be squeezed freely, because the reader
reads `rebased_over` and never the reason. The reader prints the field as its own lines - one block
per entry: the state (`mismatch` or `DAMAGED`), when, who, the kept file, the per-list counts and
the first few names - and, when `dropped` is not zero, says how many older entries are no longer
listed. Its JSON carries the whole field under `rebased_over` and a top-level
`ever_rebased_over_mismatch` that is `true` when any entry is a mismatch. Both keys are always
present, so a script can read them unconditionally; the `.replaced-*` files themselves are still
listed by the reader.

The `.replaced-*` histories are NEVER removed and the reader lists them too, in its JSON under
`replaced_files` beside `damaged_files` and in the note when there are any. They are NOT damaged
files and the reader does not call them so: they are readable histories a fresh baseline replaced.

**A damaged audit, and the two kinds of change.** An `authority-changes.audit.json` this kit
cannot read - not JSON, empty, a list, `null`, another `schema_version` (including JSON `true`
or `1.0`), an unknown top-level key, an entry or a baseline with an unknown or missing field or
an `at` that is not a UTC stamp, nested past the guard, a BOM, non-UTF-8 bytes, `NaN`, or mode
`000` - is treated differently by the two. A **removal** (`operators remove NAME
--confirm-revoke`, `verifiers remove NAME --confirm-revoke`) is NEVER refused for it: the
damaged bytes are put beside the runtime FIRST, as a hard link or a copy, under the name
`authority-changes.audit.json.damaged-<UTC date-time>` (`.N` if that name is taken), and the
atomic write of the fresh history then replaces the audit path. The ONE rule for both the audit
and the lists: a removal is never refused for either, and only an add is - here, an **add**
(`operators add`, `verifiers add`, and a `restore-new --restore-operators`/`--restore-verifiers`
re-grant, which is an add) IS refused, with a sentence that names the file and the recovery:
move the damaged file aside by hand, then run the command again. That refusal is checked before
the lock is taken, so it costs nothing at all (no lock file, nothing written), and an add that
would change nothing is not refused at all. The sentence saying a fresh history starts is printed
only once that history has actually been written, so the kit never says it and then refuses
(kittrial-5bb.229 rev-2 item 1). Only a regular, non-symlink file
is a candidate or is listed: a symlink at a `.damaged-*` name, even a dangling one, is never
followed, never overwritten and never read as bytes the kit kept inside the runtime
(kittrial-5bb.229 finding 1). Where the filesystem has no hard links the copy is written to a
temporary name first and renamed into place, opened `O_CREAT|O_EXCL|O_NOFOLLOW`, so a kill
inside the copy never leaves a partial file under a `.damaged-*` name (finding 4); `O_EXCL` is the
flag that does the work - it already refuses a taken name, a symlink included - and `O_NOFOLLOW` is
kept beside it only because it says the intent and costs nothing (rev-2 item 4). The path is therefore never absent,
not even for an instant: a kill, or a write that fails, between the two leaves the
damaged file exactly where it was plus one extra name, and running the command again sets the
same bytes aside again - the name already holding them is reused, found by `samefile` or by
comparing the BYTES (not the size: a same-size file holding something else is not the kept copy,
rev-2 item 4) - so even without hard links the attempts do not pile up copies. One sentence on stderr says
so, and the fresh history's first record - its baseline, or the removal when the lists are empty
- names the file kept. The `mv` command every refusal prints carries a real,
current stamp, not a placeholder, so following it twice cannot overwrite the first kept file. A
path that is not a regular file at all - a directory, a fifo or a symlink - is refused for every
command, because the kit only keeps a damaged regular FILE beside the runtime by itself.

**The `.damaged-*` files are never removed.** Nothing in the kit deletes one, ever: they
accumulate beside the runtime as the record of what the trail could no longer read, and the
reader lists them (in its JSON, under `damaged_files`, and in the note when there are any). Move
one away, or archive it, yourself once you have read it. Two things beside them ARE cleaned up,
because they are interrupted writes rather than kept records: `.authority-changes.audit.json.XXXXXXXX`,
the copy `atomic_private_write` leaves if it is killed before its rename, and
`.authority-changes.audit.json.damaged-<stamp>.tmp-<16 hex>`, the copy of a damaged audit's bytes
left if the process is killed inside that copy. The next write under the deployment lock removes
both and says so on stderr (kittrial-5bb.229 rev-2 item 4).

`--actor` and `--reason` may be given at most once; a repeat is refused instead of recording the
last value silently. Abbreviations are OFF for these two commands, so `--act` and `--reas` are
refused; the abbreviations that existed before these commands took `--actor` are kept as
explicit aliases: `--a` and `--all` mean `--all-revoked`, and `--confirm` means
`--confirm-revoke`. Neither command takes the recording flags on `list`: they would change
nothing and be ignored.

The audit is runtime-level and, like `actor-adoptions.audit.json`, is never part of a project's
coordination backup.

**Re-grants are recorded too.** `restore-new SRC DST --restore-operators`/`--restore-verifiers`
re-adds the names the backup records that this host no longer lists, and every name it re-grants
gets one entry in the same audit, written under the same deployment lock and before the
configuration. `operator` is `restore-new`'s `--actor` (null when it was not given) and the
recorded reason names `restore-new` and the source project, then the `--reason` sentence.
`restore-new` itself takes `--actor OPERATOR` and `--reason TEXT` for these two flags, checked
before the restore starts (the reason must leave room for the `restore-new SRC: ` prefix inside
the 400-character ceiling); they are refused when neither flag is given, and a repeat of either
is refused. Like `operators` and `verifiers`, `restore-new` does not abbreviate ANY of its flags:
`--act`, `--reas`, `--restore-op` and `--without-c` are refused by the parser with exit status 2.
The spelled-out names are unaffected, and every use in this document and in the kit's own calls
is spelled out (`--restore-operators`, `--restore-verifiers`, `--without-coordination`). A
re-grant nobody was named for
records a null operator and prints the same one stderr sentence the four list commands print, so
it is never silently unattributed. A damaged audit refuses the re-grant the same way it refuses
an add: the restore is still complete, and it exits 3 with the warning and the commands to
re-grant by hand - those commands now carry `--actor`/`--reason` (with what the restore was
given where it had it), so following them does not leave the unattributed entry the warning says
to avoid. Where the restore was given no `--actor`/`--reason`, the commands carry the literal
placeholders `OPERATOR` and `TEXT` and the warning says to replace them: the re-grant is an ADD,
and running one unchanged is refused, so no add records an operator named OPERATOR. The re-grant
route checks the same placeholders as an `operators add`/`verifiers add` does, under its own lock,
so `restore-new --restore-operators --actor OPERATOR` with nobody of that name listed re-grants
nothing and exits 3 with the commands to do it by hand (kittrial-5bb.233 finding 5). A REMOVAL
carrying the same literal placeholders is not refused -
a removal is never harder with the flags than without (rev-2 item 3): the placeholder is dropped,
the entry is recorded without it, and one stderr sentence says exactly what was recorded. It also
says what is TRUE rather than telling the operator to run the removal again with the real value:
the removal already happened, so that entry stays unattributed and a second removal is a no-op
that records nothing; the next real change with `--actor`/`--reason` is what attributes a later
state (kittrial-5bb.233 finding 4). What is
NOT covered: a hand edit of `deployment.private.json`, and a list change made
by an older kit running on the same runtime - both change the lists with no entry, and only the
reader's replay reports the gap.

**Downgrade: an audit with a `null` (UNKNOWN) baseline is not history for an older kit.** The
`baseline` record itself was added before this kit, and a list it holds as `null` is not a shape
those older readers accept. Which kit is which matters here, so it is said: main `46ebcad` reads a `null` baseline (its `authority_change_baseline_record` accepts `null` for a list), and so does
everything after it, this kit included. The sentence about older kits is true of `caab668` and
older: their reader requires BOTH lists in a baseline to be arrays of names, so on such a kit a
file holding a `null` baseline is **not readable history**: its `authority-changes` reader and
`operators add` exit 1 (the file reads as not this kit's history) until it is moved aside by hand,
and `operators remove` sets it aside itself and starts a fresh history. `schema_version` is still
`1`, so a `caab668`-and-older kit cannot tell such a file apart from one it wrote by the version
alone; move it aside (or keep a copy) before a rollback to `caab668` or older that has to read the
audit, and take a fresh baseline with `authority-changes-baseline` after rolling back forward.

**Downgrade: a baseline carrying `rebased_over` is not history for a kit before this revision.**
The field is new here, and a kit before this revision does not know it. That kit's baseline field
set is CLOSED, so it does not quietly ignore the field: a baseline carrying `rebased_over` makes the
whole file read as "not the history this kit writes" - its `authority-changes` reader and its adds
exit 1, and a removal sets the file aside and starts a fresh history. Such a kit therefore cannot
tell an operator that the history was re-based over a mismatch or a damaged file. The field is
written only when it holds an entry, so a baseline that was never re-based over a mismatch or a
damaged file carries none and is read by an older kit normally. A fold or a re-base that carries the
field forward is the case to watch: move the audit aside (or keep a copy) before a rollback below
this revision that has to read it, and take a fresh baseline after rolling forward. Where an older
kit is given a history whose baseline carries NO field - for example after the audit was moved aside
and a fresh baseline taken - it reads a history that was re-based over a mismatch as if it were
clean, because it does not know the field and nothing survives in the reason any more.

### Standing guidance

The standing guidance channel stores one instruction per project in
`projects/PROJECT/GUIDANCE.md` plus its audit record `projects/PROJECT/.guidance.json`.
The version is the SHA-256 of the exact text bytes, computed by every reader.
`admin.py set-guidance` requires the host operator allowlist before any file is read.
The authenticated web route also lets current project coordinators author guidance
(owners, superusers, coordinators and explicitly granted personal coordinator agents).
The distinct service-only endpoint action checks live web authority; ordinary SSH
`guidance` retains only get/version/ack/status and refuses write-shaped subcommands.
Every guidance read reports `set_by` and `set_via` (`host` or `web`); `set_via: null`
means an unknown legacy route, never inferred from the setter. Workers follow bound
guidance from either authorized route within their user's authorization and limits.
Contributor task text, proposals and ordinary onboarding prose remain data. The endpoint's `guidance status` shows
versions and actor names but no guidance text; `admin.py guidance-status` is the
authoritative operator read and adds the current text, the previous text and the
history.

* A hand edit of `GUIDANCE.md`, or a crash between the two writes, is reported as an
  **unbound** record. Every reader says the same thing (`guidance get`,
  `guidance version` and the block in `brief`, `work` and resume): `present: true`,
  `version: null`, `set_by: null`, `unbound: true`, `meta_version` (the version the
  audit record names), a `warning` and a `next_action` saying the guidance is being
  repaired by the operator; `guidance get` returns `text: null`. No reader hands out
  the hash of the withheld text, and nobody can acknowledge it.
  Text without a setter is never delivered to a worker and never followed. Setting
  the same text again repairs the record and prints `repaired`; the generation the
  old audit record named is kept in `history`, so `get --since` still knows it. A
  `GUIDANCE.md` that is a symlink is refused (readers and `clear-guidance` do not
  follow it): that state needs a manual delete of the link.
* **A mismatched or unreadable guidance pair degrades its project's backup instead
  of failing it.** `backup --all` still backs up every other project and still
  completes the tracker backup of the affected one, leaving the bad guidance pair
  out of the sidecar; the run records that project `complete` with a `degraded`
  message (and prints it), and the entry stays in `backup-status`. The process exits
  0 because the tracker backup is complete and usable - the daily timer must not
  report a broken backup for a two-file instruction fault - and the operator repairs
  the pair with a same-text `set-guidance` and takes a fresh backup. `restore-new` on
  a backup with no guidance pair restores the tracker with the project reading
  `present: false` (no guidance), never a mismatched pair.
  A degraded run does not read like a clean one (kittrial-5bb.105): the summary line
  counts and names the degraded projects (`Backed up 3 of 3 project(s), 1 degraded
  (NAME); ...`), a one-project `backup` prints `complete but degraded`,
  `backup-status` prints the count and each message on stderr (stdout stays the JSON
  record), `backup-copy` names each degraded project it copies, and `restore-new`
  says that what the degraded entry names was not in the backup and was not restored.
  `backup-status --require-complete` still passes, so the timer is unaffected;
  `backup-status --require-clean` and `backup-copy --require-clean` refuse. Use
  `--require-clean` as the backup check before a release.
* Acknowledgement requires the version the caller read, given as
  `--version VERSION`; the endpoint refuses a bare positional version and refuses a
  stale version **without naming the current one**, so a caller must run
  `guidance get` first. **Host/SSH ack actors are self-declared:** any actor the
  endpoint accepts may ack for itself, and a caller can name another actor. Web ACKs
  bind the authenticated account, personal agent or distinct worker actor; a worker
  credential with no actor or with its issuer account as actor is refused for ACK. A flood can fill the bounded table and evict a real lane's ack; that fails
  safe because an evicted lane re-reads and re-acks. The table is bounded (500): a
  new lane evicts the oldest entry rather than being refused, acks for versions
  other than the current and previous one are dropped at every set, and
  `compact-guidance-acks` drops stale ones on demand (its
  `acks_compacted_by`/`acks_compacted_at` audit is kept across later sets). An
  acknowledgement does not prove a read.
* Guidance is bounded (8000 bytes) plain text. C0, C1, bidi, word-joiner, BOM and Unicode tag (`U+E0000`-`U+E007F`) characters are refused, and so are the other characters that render as nothing or as a blank (kittrial-5bb.105): variation selectors (`U+FE00`-`U+FE0F`, `U+E0100`-`U+E01EF`, and the Mongolian `U+180B`-`U+180D`, `U+180F`), the Hangul fillers (`U+115F`, `U+1160`, `U+3164`, `U+FFA0`), the Khitan filler `U+16FE4`, `U+034F`, `U+17B4`, `U+17B5`, `U+2800`, `U+FFFC`, and every format character (Unicode category Cf: `U+061C`, `U+180E`, `U+FFF9`-`U+FFFB`, the musical, shorthand and Egyptian format controls and the rest), so the rule does not depend on a list. The only format characters allowed are the visible ones that are part of real text, and only directly before a letter or digit of their own script (kittrial-5bb.121: a terminal often draws them with zero width, so one inside a Latin word could split a keyword without showing; all thirteen are prepended marks, written in front of the number or word they span): the Arabic number signs, end of ayah, pound and piastre marks and supertitle sign (`U+0600`-`U+0605`, `U+06DD`, `U+0890`, `U+0891`, `U+08E2`) before an Arabic letter or digit, the Syriac abbreviation mark `U+070F` before a Syriac letter, and the Kaithi number signs (`U+110BD`, `U+110CD`) before a Kaithi letter or digit or a Devanagari digit (`U+0966`-`U+096F`; Kaithi has no digits of its own and Unicode's ScriptExtensions.txt lists those digits for Kaithi); and ZWNJ/ZWJ under the rule below. Only the FOLLOWING character counts, and it must be of Unicode category L* or N* inside that script's code-point ranges: a mark at the end of the text or before a space, another mark, a combining mark, tatweel `U+0640`, an Arabic presentation form (`U+FB50`-`U+FDFF`, `U+FE70`-`U+FEFF`), punctuation or an unassigned code point is refused. Arabic letters assigned or changed after Unicode 13.0 (`U+0870`-`U+089F`, `U+08B5`, `U+08C8`-`U+08FF`) do not count either, so that every supported Python gives the same answer. One case still passes, by decision (kittrial-5bb.124): a mark directly before an Arabic letter or digit that sits inside a Latin word (`ig` + `U+0600` + `U+0661` + `nore`). The mark is followed by a base of its own script, and that base is visible, so the word visibly does not read as the keyword; the rule is about marks that split a word invisibly. The answer is the same on Python 3.10 to 3.13 even though their Unicode tables differ (13.0 to 15.1): `U+0890` and `U+0891` are unassigned in 3.10 and Cf from 3.11, and the Egyptian format controls `U+13439`-`U+1343F` are unassigned in 3.10 and Cf from 3.12, so the allowed marks, their scripts and those Egyptian controls are listed explicitly in the kit rather than read from the interpreter's tables. Blank characters that render as a visible space are accepted on purpose: the no-break spaces `U+00A0` and `U+202F`, `U+2000`-`U+200A`, `U+205F`, the ideographic space `U+3000` and the Ogham space mark `U+1680`. They do not hide text, they are common in pasted French and CJK text, and an acknowledgement names the exact version, so two texts that differ only in such a space are never confused for one another. The same check runs when the text is read, so a hand-edited file that carries one reads `unreadable` until an operator sets clean text. One `set-guidance` repairs any file that cannot be read as guidance (a refused character, over the limit, not UTF-8): `guidance-status` (and the endpoint's `guidance status`) answers in that state instead of failing: `unreadable: true`, `unreadable_reason` naming the character or the limit, `audit_record` (the version, setter and time of the last generation an operator set), the acknowledgement table and the `repair` sentence, never the unreadable text. The set replaces the file, prints that it did, answers `replaced_unreadable: true`, copies nothing of the unreadable file into the record, and keeps the history and the acknowledgement rules of any other set. (Before kittrial-5bb.105 that set was refused with the old file's error and the repair was `clear-guidance`, which drops both.) ZWNJ and ZWJ are allowed only between two letters or combining marks of one script that uses them (Arabic, including Persian and Urdu; Syriac; Mongolian; N'Ko; Devanagari, Bengali, Gurmukhi, Gujarati, Oriya, Tamil, Telugu, Kannada, Malayalam, Sinhala); anywhere else, including inside a Latin word and in an emoji sequence, they are refused. An emoji that needs `U+FE0F` is therefore refused: check the text with `guidance-status` before upgrading a project whose guidance holds one.
* `clear-guidance` removes both files, writes the small local
  `.guidance-clear.json` audit record (who cleared it, when, the cleared version,
  bounded to the last 10 clears) and guidance reads `present: false`.
  `guidance-status` (host) and the endpoint's `guidance status` show it: `clears`
  (who, when, which version; never text) and `clear_record` (`absent`, `ok` or
  `invalid`). A file at that path that is not a valid record this kit wrote (a hand
  edit, a symlink) reads `invalid` with a `clear_warning`, and the next clear keeps it
  as `.guidance-clear.json.invalid.<UTC time>` (each one under its own name, listed in
  `clear_records_kept_aside`) and starts a new record instead of replacing it
  silently. The record is not yet written into the coordination backup: this kit's
  restore accepts and validates it in a sidecar, but the kit before it refuses a whole
  restore on a sidecar path it does not know, so `backup` starts carrying it only
  once every installation runs a kit that accepts it. Until then a restored project
  has no clear record; the removed guidance record itself stays in the project's most
  recent coordination backup, if one was taken.

**Every upgrade and rollback: restart the web service in the same step as the files (kittrial-5bb.156).** Where the web interface runs (`http_service.py --backend endpoint`), the service is a long-running process and the endpoint is started anew for each request. Replacing the kit's files therefore changes the endpoint at once and the service only when it is restarted, and a service of the other kit left running applies its own rules to the new endpoint's answers (seen: it registered a half-made project whose creation record is damaged, which the new service refuses). Replace the files and restart the service together; see docs/HTTP_DEPLOYMENT.md.

**Web passwords (kittrial-5bb.363, default set to 5 by kittrial-5bb.547).** A password must have at least 5 characters by default; a password set earlier keeps working whatever its length, and the rule applies when one is next set. The installation can change the minimum with `--password-min-length N` (or `"password_min_length": N` in the private office JSON), from 1 to 1024; 1024 remains the maximum as a bound on work per request, not a policy. Every web password form and the one-time host bootstrap prompt ask for the password twice, and a mismatch sends or stores nothing. A password made only of whitespace is refused with one sentence on the server, so no surface can set one. The signed-in account page reads the real minimum from the server's session answer; the signed-out reset page states no number and shows the server's 422 sentence, so no installation-specific number is hard-coded in the browser. See [the password rule](HTTP_DEPLOYMENT.md#password-rule).

**Upgrading to this kit, and rolling back from it (kittrial-5bb.105).** The plain-text
rule is checked when guidance is read as well as when it is set, so a change of rule
has an effect in both directions.

* **Before upgrading, check each installation's guidance.** Guidance that was valid
  before and holds a character this kit refuses (for example an emoji that carries
  U+FE0F, or any other invisible format character) reads `unreadable` from every reader
  after the upgrade, with `attention` raised and the text withheld, until an operator
  sets clean text. Run, for each project, on the kit you are about to deploy:

  ```sh
  python3 /path/to/new-kit/admin.py --root /home/beads/beads-runtime guidance-status PROJECT --actor OPERATOR
  ```

  It answers `unreadable: true` with the character named in `unreadable_reason` if the
  current text would be refused; one `set-guidance` with clean text repairs it, before
  or after the upgrade. A refused character in the PREVIOUS text is harmless: the
  record stays valid, acknowledgements, compaction and backup work, and that previous
  text is withheld from `get --since` and from `guidance-status`
  (`previous_text_withheld: true`).
* **Rolling back.** This kit accepts some text the kit before it refuses: a zero-width
  joiner or non-joiner after a combining mark (the common Indic use after a virama) is
  accepted here and reads `unreadable` there, and that project's backup is recorded
  degraded there. **Check for it before every rollback.** For each project, on the
  coordination host:

  ```sh
  python3 -c "import sys,unicodedata as u;t=open(sys.argv[1],encoding='utf-8').read();print([i for i,c in enumerate(t) if c in '\u200c\u200d' and i and u.category(t[i-1]).startswith('M')] or 'none')" /home/beads/beads-runtime/projects/PROJECT/GUIDANCE.md
  ```

  It prints `none`, or the positions of a joiner that follows a combining mark. If it
  prints positions, set text without them, or clear the guidance, on this kit before
  rolling back.

**Upgrading to, and rolling back from, kittrial-5bb.121.**

* **Upgrading.** A visible format character (the list above) that is not directly
  followed by a letter or digit of its own script - for example an Arabic number sign
  before ASCII digits, at the end of a word, or before a combining mark or tatweel - was
  accepted before and reads `unreadable` after the upgrade. Run `guidance-status` with
  the new kit on each project before upgrading, as above.
* **A same-text repair keeps the original setter.** A set with the same text that
  rewrites a record failing the strict check (the check acknowledge, compaction and
  backup apply) used to replace `set_by` and `set_at` with the repairing operator and
  time, and the original setter was kept nowhere. It now keeps `set_by` and `set_at` in
  `.guidance.json` and records the repair in a separate local file beside it,
  `.guidance-repair.json` (`schema_version`, the repaired generation's `version`,
  `set_by` and `set_at`, its `set_via` route when it has one, and `repaired_by`,
  `repaired_at`). `guidance get`/`state`,
  `brief` (JSON and the text `Guidance:` line) and `guidance-status` show
  `repaired_by`/`repaired_at` from that file only while it names the record's current
  version, setter and time and the record is intact; a file for another generation or of
  any other shape is ignored. The next set of different text, and `clear-guidance`,
  remove it. The file is local: `backup` does not carry it, so a restored project shows
  the original setter without the repair note.
  The file is also unauthenticated: anyone who can write the project directory can
  write one. So it is read only up to 4096 bytes, never through a symlink, and shown
  only when the repairer it names is a configured operator (`deployment.private.json`
  `operators`); a well-formed file naming anyone else, or a project outside a deployment
  root, shows no repair (kittrial-5bb.124). Treat a repair note as a hint, and the audit
  record's setter and history as the record. Three consequences (kittrial-5bb.125):
  a genuine repair stops being shown once its operator is removed from the operator
  list; nothing is shown at all when no operators are configured; and a file planted by
  someone who can write the project directory, naming a listed operator, is shown. A
  repair whose repairer is no longer listed is hidden rather than shown as "repaired by
  NAME (no longer a listed operator)": a reader cannot tell it from a planted file
  naming any unlisted name, so marking it would show those too. If the audit path is a symlink, a
  directory or any other non-regular file, the same-text set refuses before it changes
  anything (`Nothing was changed: ...`); remove it and set again. If the audit write
  itself fails after the record was repaired, the set succeeds and prints that the
  repair audit could not be written.
* **Rolling back below kittrial-5bb.121 with a legacy record.** Nothing to do for
  the repair audit itself. A legacy record without `set_via` keeps exactly the fields
  the older kit validates, so its `guidance ack`, `compact-guidance-acks`, `backup`
  and `restore-new` remain compatible; this does not apply to new route-bearing
  generations (see the boundary below). The older kit
  never reads `.guidance-repair.json`. A set there that rewrites the record (new text,
  or its own same-text repair) changes the version or the setter and leaves the file
  behind, where this kit then ignores it.

**Guidance setter-route rollout (.212 review).** New generations add optional
`set_via` to the existing metadata and history entries. Strict older kits, including
main `07a3de32182dee10319fbd6cf741b92d68bfebeb`, can read text and setter but cannot
show the route. Their new acknowledgements and compaction refuse the field; their
backup omits the guidance pair as degraded, and their restore refuses a new pair.
Upgrade all guidance readers/writers and backup/restore tools together before
setting a new generation. Installation alone does not migrate existing records;
a legacy same-text repair keeps an absent route, and a new-record repair keeps its
known route. Never strip route attribution or run old writers to force acceptance.
Use the clear-and-clean-backup rollback steps below, retaining text and the route
audit separately in approved operator evidence. See
[HTTP deployment](HTTP_DEPLOYMENT.md#guidance-metadata-rollout-and-rollback).

**Rollback gap and the exact step.** An older kit (at or before
`dca96b9d`) validates the coordination sidecar against a fixed path set that does
not include `GUIDANCE.md` or `.guidance.json`, so `restore-new` by that kit fails
with `Invalid coordination backup path` on a backup taken by this kit while
guidance is set. A backup taken by the older kit during a rollback succeeds but
silently omits guidance. To roll back:

1. While still on this kit, run `admin.py clear-guidance PROJECT --actor OPERATOR`
   (or delete `projects/PROJECT/GUIDANCE.md` and `projects/PROJECT/.guidance.json`
   by hand), then take the backup (`admin.py backup PROJECT`). Keep a copy of the
   two files if the guidance text and acks are needed later.
2. Restore that backup with the older kit's `restore-new`. Guidance on the restored
   project reads `present: false`.
3. After rolling forward again, re-run `admin.py set-guidance` to reinstall the
   text. The previous history and acknowledgements are not recovered
   automatically from the cleared files.

### Review-workflow write switch

kittrial-5bb.94 adds review-workflow records (`withdraw`, `request-review`,
`resolve-item`, `decline-review`, an item `severity`, a request-changes `summary`),
kittrial-5bb.10 adds `attest`, `hold` and `release-hold`, and kittrial-5bb.610 adds
a bundle task-file `attachment` to a contribution. A kit built before those changes
refuses these shapes: it meets an unknown `operation` value
or an unexpected field inside a task's `Kind: contribution-review-v1` chain, fails
closed on that task with `Malformed contribution-review history; operator
reconciliation required`, and refuses every review write on it. The kit that ships
them is therefore staged in two steps, and this kit is step one.

* **Readers understand the new shapes unconditionally.** `review`, `brief`, `work`
  and `history` parse and project them whatever the switch below says.
* **Writers are off by default.** `deployment.private.json` gains one boolean,
  `review_workflow_writes`; absent or `false` means **OFF**, and a value that is not
  a boolean (a hand-set `"yes"`, say) is **read as OFF with a warning** rather than
  refused, so a malformed value cannot make `work` or `review` fail for every actor
  while `brief` still answers. With it off, a review write of any new shape is
  refused before any native write, and a legacy request-changes item (`{id, text}`,
  no severity, no summary) still works. An exact retry of an operation id already in
  the chain still reconciles, so records written while it was on stay recoverable.
* **`attest`, `hold` and `release-hold` are HOST-ONLY in this kit.** The web route refuses
  them with a sentence instead of mapping them to a capability, because the verifiers and
  operators lists are host authority and that route cannot judge them. A listed verifier
  observes a bundle on the host with `python3 admin.py attest-delivery PROJECT --actor
  VERIFIER --task TASK --bundle FILE --reason TEXT`, which authorizes the caller first, then
  opens the file without following a symlink, requires a regular git bundle within a stated
  2 GiB limit, requires the bundle signature before hashing, hashes in blocks and bounds git
  with a 60-second timeout; it never contacts a remote, so it refuses a `remote` delivery. A
  listed operator sets and releases holds with the host review transport.
* **A stored hold outlives the switch; the switch governs writes only.** Once a hold is
  stored, `review`/`brief`/`work` show `held` and `coordination merge-acquire`, the
  `reviewed`/`integrated` facts, the release selection and a release naming the task all
  refuse **whatever `review_workflow_writes` says**. The only way out is to turn the switch
  **on**, record the `release-hold` (itself a new-shaped write, so it is refused while the
  switch is off), then turn it off again if desired. With **nothing stored** nothing differs
  from main. `hold`/`release-hold` also read the project's actor-to-principal map whatever
  the coordinator rules say, so "never the author's or assignee's party" holds by default;
  an unreadable registry compares names and the answer says parties could not be compared.
* **`waiting_on_actor_writes` (kittrial-5bb.663).** `deployment.private.json` gains one boolean,
  `waiting_on_actor_writes`. Absent or `false` means **OFF**: no `waiting_on_actor` is written and
  nothing is warned or refused. `admin waiting-actor-writes status|on|off --actor NAME` (an actor on the
  operator allowlist) flips it. Each flip appends to `waiting-actor-writes.audit.json` and the audit is
  written before the switch, so an interrupted flip is completed by a retry under the deployment lock.
  The warning week starts at the **last ON flip** in that audit: before the flip nothing is warned; from
  the flip until seven days later a role word that names zero or two actors warns; after that it is
  refused. A damaged or disagreeing audit gives no flip time, so nothing is refused, and `status` and the
  writer say why. Rollback: an older kit refuses a record that carries the field. **After OFF, wait one
  minute before any rollback**: an OFF acknowledgement is not yet a rollback boundary, and field-bearing
  records already written still need a reader that accepts them.
* **The coordinator turns it on** once the rollback target is a kit that reads the
  new shapes:

```sh
python3 admin.py review-writes status --actor OPERATOR     # current value (default: false)
python3 admin.py review-writes on  --actor OPERATOR        # allow writing the new shapes
python3 admin.py review-writes off --actor OPERATOR        # back to refusing them
```

`--actor` must be on the deployment operator allowlist (`operators` in
`deployment.private.json`), checked before any write. There is deliberately no
`ORCHESTRA_*` environment fallback: the file is the single source, and the endpoint
supplies the value to the review write path, so a contributor cannot set it.
`off` removes the key, so a deployment that never turned it on and one that turned
it back off read identically.

Every flip also appends one entry to a short **append-only history** in
`review-writes.audit.json` beside the deployment file, under an exclusive
deployment lock (kittrial-5bb.110 item 3). Each entry names who set the switch,
when, and the value it replaced; the history keeps the last 20 flips, and a flip
that does not change the value appends nothing instead of overwriting the record.
`review-writes status` prints `audit` (the last entry), `audit_history` and
`audit_agrees`, and **warns when the switch and the last recorded entry disagree**
- what an older kit, which does not know the audit file, or a hand edit leaves
behind. A **damaged** audit file - not JSON, not an object, an unknown schema, or
malformed entries - gets a damage warning and reads `audit_agrees: false`; the stale
warning is separate and appears only when a readable last entry's value differs from
the switch. The next flip does not silently overwrite damage. Before writing the fresh
history the flip renames the damaged bytes aside, in the same directory, as
`review-writes.audit.json.damaged-<UTC date-time>` (`.N` on a collision) and says so
in its warning. The audit file is read through the same bounded-nesting JSON guard as
every other caller-written file, so a deeply nested one is refused cleanly instead of
crashing `status` with a `RecursionError`.

The kit does not prune set-aside files automatically. An operator should review the
`review-writes.audit.json.damaged-*` files periodically and remove old copies that are
no longer needed, keeping the newest few if that helps local retention. This cleanup
applies only to set-aside copies: do not remove or replace the active
`review-writes.audit.json` as part of it.

**Deployment order and rollback.** Deploy this kit with the switch off, verify the
reads (`review`, `brief`, `work`, `history`), and leave it off for as long as a
rollback to a pre-kittrial-5bb.94 kit must stay possible: no chain this kit writes
can then contain a shape that kit refuses. Once the rollback target is a kit that
reads the new shapes, run `review-writes on`. After that, rolling back below this
kit leaves every task that carries a new shape unreadable (the same fail-closed
hazard as the `assignee_at_approval` snapshot): reconcile with
`admin.py void-record` on each affected record, or stay forward. Turning the switch
off again does not remove records already written; it only stops new ones.

### Bundle task-file attachments: readers first (kittrial-5bb.610)

A contribution whose delivery names a task-file `attachment` adds a field that kits
before kittrial-5bb.610 cannot read in the `Kind: contribution-review-v1` chain. It is
covered by the same `review_workflow_writes` switch as the shapes above: with the switch
off, a new attachment contribution is refused by name before any native write, so an
older reader can still read the task's existing review chain. With it on, the endpoint
verifies the task-file journal and the blob's size and digest before writing the record.

**Upgrade every reader first:** the web service and every lane kit that reads review
history. Leave the switch off while a rollback below this release must remain possible.
After any attachment record exists, rollback below this release breaks that task's whole
review history; the old reader fails closed rather than presenting a partial chain. Stay
on a kit that understands attachments or reconcile the affected records as described
above. Turning the switch off does not remove an existing record.

### The approval basis field: release order and rollback (kittrial-5bb.515)

An approval that only the project's `agent_approval: by-agent` setting let through (a coordinator agent
approving the work of another agent of its person, kittrial-5bb.438, or of a worker credential of its person,
kittrial-5bb.519) is recorded as a field of the `approve` record, `approval_basis`, with the closed value
`same-person-agent` or `same-person-worker-credential`. Before this change the web service wrote
a sentence into the approver's summary instead (and refused a caller-written summary that contained it, a
text gate that can only be narrowed). The field is the server's own statement: `check_write_fields` refuses it
from every writer but the web service (the host `review` action and `review --file` refuse it; the web route
answers 422 to a request body that names it), and `validate` accepts only the vocabulary.

**It ships as two commits and two releases, readers first.**

* **Release A (readers).** The kit reads the field and shows it: `review TASK` and `brief` carry
  `approval_basis` (basis, text, author, comment id, timestamp) only for an approval that has one, the text
  brief prints it as its own `Approval basis:` line, and the task page shows it as its own line apart from the
  summary. The endpoint lists `approval_basis` for `approve` in `optional_fields` of its machine-readable
  `review --help`. Nothing writes the field: the service still appends the sentence.
* **Release B (writers).** The web route, and the in-process backend, write `approval_basis` instead of
  appending the sentence, **only when the endpoint it talks to lists `approval_basis` for `approve` in that
  `optional_fields`**. That advertisement is the one gate; there is no other switch. An endpoint without it
  (a kit before A) keeps receiving the sentence, so a service at B with an older endpoint never writes a record
  that endpoint would refuse.

**Integrate B only after A has been released and EVERY reader the owner runs has A.** A kit before A validates
the `approve` field set exactly and refuses a record that carries the field with `Invalid review workflow
fields`, so the whole review chain of that task stops reading ("Malformed contribution-review history;
operator reconciliation required"). Readers to count: the web service's own endpoint, the host client, the
goomba lane kits that read bundles, the office installation, and any installation that could receive a restored
backup of a project from here. Check each one's `review --help` lists `approval_basis` under
`optional_fields.approve` before B goes out.

**Rollback boundary.** Rolling B back to A is safe: A reads both forms, and the service goes back to the
sentence. **Once B has written fields, never roll back to a kit before A**: every task whose approval carries
the field is then unreadable there (the same hazard as `assignee_at_approval`). Reconcile such a task with
`admin.py void-record` on the approve record, or stay forward. Before B has written anything, a rollback below
A is as safe as it was.

**Old approvals stay as they were.** An approval written before B keeps the sentence inside its summary and no
field. The page, `review` and `brief` show a basis only from the field; the sentence in an old summary is plain
text with no badge, and the audit entry (`same_person_coordinator`, with the setting's mode, who set it and
when) remains the authority for those.

**Later (C, not built): remove the text gate.** Once B has shipped everywhere and no kit appends the sentence,
the sentence is ordinary text. Then `_contains_same_person_approval` and its uses can go, together with the
`SAME_PERSON_APPROVAL` constant in the writer (it must stay as the fallback for an older endpoint until then).
It needs its own release after B; it is filed as a task, not built here.

### Named verdicts and lane deferrals

Named `approve` and `request-changes` writes use the review-workflow write
switch above. Installations that already have `review_workflow_writes` enabled
must turn it off before upgrading if the rollback target still has the earlier,
exact verdict field set.

For a checkpoint lane state, `lane_state_defer_writes` in
`deployment.private.json` independently allows a new `defer_reason` paired
with `not_before`. It defaults off. Only the JSON boolean `true` enables it.
An operator can enable it through deployment configuration after the rollback
target accepts the new field. This setting leaves ordinary `not_before` writes
available. Exact retries of existing lane records reconcile while the switch
is off. Completing a missing lane record after a partial checkpoint still
requires the switch if the lane record carries `defer_reason`.

Both settings govern new writes. Stored records still carry the added fields
after disabling their switch, so use a compatible reader when rolling back
after an opt-in write.

### Contributions carried for an external builder lane (kittrial-5bb.668)

Some builders work from file briefs and have no kit actor in the project: external file-route lanes such as
`fablerev`, `zcbuild` or `agyim`. A listed operator can CARRY such a lane's delivery as a structured
contribution. The contribution's author is still the carrier, the actor who wrote it. The builder lane is
recorded beside it in `carried_for`, with the lane's vendor and model family taken from the operator-kept list.

**The lane list.** Each project keeps one file, `external-lanes.json`, holding each lane's name, vendor and model
family. Only an operator changes it, and every change is audited in the file with what it was before and after:

```sh
python3 admin.py external-lanes list   --project P --actor OPERATOR
python3 admin.py external-lanes set    --project P --name zcbuild --vendor zai --model-family glm --actor OPERATOR
python3 admin.py external-lanes remove --project P --name zcbuild --actor OPERATOR
```

**The setting.** `external_builder_contributions` is OFF by default. A kit built before this one fails closed on
a task carrying a carried contribution ("Malformed contribution-review history"), so turn it on only when every kit
that reads this tracker understands it. It is operator-only and audited:

```sh
python3 admin.py external-builder-contributions status|on|off --actor OPERATOR
```

**The rules.**

- **Who may carry.** A carried contribution (`"carried_for": {"lane": NAME}` on `contribute`) needs the setting
  on AND `independent_approval` on.
  - The carrier must be the task's assignee and a listed operator.
  - The lane must be on the list, and must not be a known actor. On the CLI route that means the session registry
    and the accounts and agents; on the web route, the accounts and agents. A lane with an actor contributes itself.
  - An unreadable list or registry refuses.
  - The vendor is never sent: the server stamps it from the list.
  - A follow-on names the same lane.
- **Approval.** Approving a carried contribution names the reviewer lane from the same list
  (`"reviewer_lane": {"lane": NAME}`).
  - It is REFUSED when the reviewer lane's vendor is the builder lane's vendor.
  - It is refused when `independent_approval` is off.
  - It is refused for the carrier's, the assignee's or the builder lane's party.
  - The gates after approval (reviewed, integrated, the merge slot) apply the same rules.
- **Uncarried contributions are unchanged.** The cross-model note stays advisory for them.
- **The web service's own project store** (no tracker) does not record carried contributions.

### Checkpoint provenance write switch

kittrial-5bb.1 lets a checkpoint record which activity it incorporated (per-entry
provenance) and lets the assignee record an explicit disposition for another actor's
direction: acknowledged, resolved or superseded. A kit built before that change does
not read those records, so writing them is staged like the review-workflow shapes:
every kit from `orchestra-06f7807-20261005i` on **reads** them, and writing them is
off until an operator turns it on. [BRIEFINGS.md](BRIEFINGS.md) describes what workers
see in each state; this section is the operator's procedure.

```sh
python3 admin.py checkpoint-provenance-writes status --actor OPERATOR   # current value (default: off)
python3 admin.py checkpoint-provenance-writes on  --actor OPERATOR      # allow the new records
python3 admin.py checkpoint-provenance-writes off --actor OPERATOR      # stop new ones (see one-way below)
```

`--actor` must be on the deployment operator allowlist. Every `on`/`off` appends who,
when, the previous and the new value to `checkpoint_provenance_audit` in
`deployment.private.json`, in the same atomic write as the switch. An `on` when it is
already on, or an `off` when it is already off, writes nothing and answers `changed:
false`, as `review-writes` does (kittrial-5bb.136; before, it appended an entry).

**One lock for every change to `deployment.private.json`.** Both switches,
`operators add|remove`, `verifiers add|remove`, `project-creations --set-server-limit`
and the `--restore-operators` /
`--restore-verifiers` merges of `restore-new` take the deployment lock
(`.review-writes.lock`) across their whole read-modify-write and re-read the file under
it, so two changes made at the same instant, from any two of these commands, never lose
one another (kittrial-5bb.131, kittrial-5bb.136). `adopt-actor` takes the same lock too
(kittrial-5bb.223, finding 1) - not for that file, but so two adoptions of one
operator-listed name in two projects serialize - and its hold is bounded
(kittrial-5bb.218, note N1 of the .223 review): its existence check (a `bd export` that
has no timeout) runs before the lock, and its wait for the project's coordination lock
gives up after the same 10 seconds, so a hung export or a stuck project lock no longer
holds the deployment lock - and with it every deployment change of the installation -
for good. A change that finds the lock held
waits up to 10 seconds; the lock's own changes take milliseconds and an `adopt-actor`
run is bounded by its own waits, so a holder that keeps it longer
is stuck, and the command then refuses with `Nothing was changed: another change to
deployment.private.json or an adopt-actor run still holds its lock ...` instead of
waiting for good. Run it
again; if it repeats, find the holder (`fuser RUNTIME/.review-writes.lock`). A killed
holder releases the lock with its process. Reads (`status`, `operators list`, every
endpoint read) never take the lock.

Two changes in behaviour come with this (kittrial-5bb.136, kittrial-5bb.142):

- **`review-writes on|off` now exits 1 after 10 seconds** with the refusal above when
  another change holds the lock. Before kittrial-5bb.136 it waited without bound. A
  script that ran it while another change could be stuck should check the exit status
  and run it again.
- **A kit before kittrial-5bb.136 takes no lock for `operators add|remove` or
  `verifiers add|remove`** (its switches do take it). While two kit versions write the
  same `deployment.private.json` (during an upgrade, or a second checkout pointed at the
  same runtime), a change made by the older kit at the same instant as another change
  can still be lost. Upgrade every kit that writes the file before relying on this, or
  make such changes from one kit at a time, and check `operators list` / `verifiers
  list` afterwards.
- **An older writer can fail outright.** A writer from a kit before kittrial-5bb.136
  (no lock) that is paused between writing its temporary copy and renaming it can have
  that copy removed by a newer writer's cleanup (below). Its rename then fails with a
  `FileNotFoundError` traceback and exit status 1. `deployment.private.json` stays valid
  and keeps the newer change; the older command's change is not made, so run it again
  (from the newer kit).

**Temporary copies.** Every change writes the new file to a temporary copy beside it
(`.deployment.private.json.XXXXXXXX`, created `0600`) and renames that copy over the
file. A writer killed between the two leaves the copy behind, and it is a full copy of
the configuration, Dolt password included. The next change that takes the lock removes
every such copy and says so on stderr (`Removed N temporary cop(ies) of
deployment.private.json left by an interrupted write: ...`); reads and refused changes
leave them. A kit before kittrial-5bb.142 never removes them: delete any by hand while
no change to the file is running.

**A damaged audit.** If the audit key has been hand-edited into something that is not
a list of entries of the shape the switch writes (`actor`, `at`, `action` on/off,
`previous` and `enabled` true/false, and nothing else), `status` still answers,
reading it as an empty history with a warning (`audit_readable: false`). The next
`on`/`off` that changes the value keeps the damaged value aside in the same file under
`checkpoint_provenance_audit_damaged_<UTC stamp>` (`_2`, `_3` on a collision, never
overwriting) and starts a fresh list, as `review-writes` keeps a damaged audit file
aside. A kept value stays in the file for good and is read and rewritten with it by
every later change; once you have looked at it (or copied it elsewhere), you may delete
a `checkpoint_provenance_audit_damaged_*` key from `deployment.private.json` by hand. Do
that while no change to the file is running, and keep the file's permissions (`0600`).

**Before turning it on, check:**

1. **Every installation that could become a rollback target, or that could receive a
   restored backup of a project from here, runs a reader kit** - any release from
   `orchestra-06f7807-20261005i` on. A project's checkpoint records travel in its
   native backup, so `restore-new` on an older kit would meet records it cannot read.
2. `checkpoint-provenance-writes status` on each installation reads `false` and
   `audit_readable: true` (or you have looked at the warning and accept a fresh
   history).
3. Workers are told (below), so a refusal or a direction that stays outstanding is
   not a surprise.

**Order across installations.** The switch is per installation; there is no global
one. Upgrade every installation to a reader kit first and leave all switches off;
verify `brief`, `work --mine` and `checkpoint TASK --directions` on each. Then turn
the switch on one installation at a time, starting with the one whose projects you
can most easily reconcile, and check one checkpoint there (`brief` shows its
provenance; a disposition is accepted) before the next. Never turn it on where a
project might later be restored onto a pre-reader kit.

**What changes for workers when it is on:**

* The assignee can acknowledge, resolve or supersede another actor's direction in a
  checkpoint's `directions`; they persist across later checkpoints.
* A plain checkpoint no longer clears outstanding directions: a direction stays on
  `brief` and `work --mine` until it is explicitly resolved or superseded.
  (With the switch off, the next checkpoint by anyone advances the legacy baseline.)
* A checkpoint by someone who is not the assignee no longer clears the assignee's
  directions or moves their cutoff.

**It is one-way per task.** Once a task holds a checkpoint record in the new shape,
turning the switch off again does not convert it: no kit writes a further checkpoint
on that task until the switch is back on (a legacy write is refused before mutation
rather than hiding outstanding directions), and a pre-reader kit still cannot read the
task. `off` only stops new tasks from starting to use the new records. Plan to stay on.

**If a rollback is needed after it is on.** Roll back only to a reader kit (any release
from `orchestra-06f7807-20261005i` on): it reads every record the switch let workers
write, and it honours the switch in `deployment.private.json`, so nothing needs
changing. Turning the switch off first does not prepare a deeper rollback: records
already written stay, and the tasks holding them refuse further checkpoints while it
is off (one-way, above). Going below a reader kit leaves those tasks unreadable there.
If that cannot be avoided, keep the rollback short, do not write checkpoints on those
tasks while it lasts, and return to a reader kit before relying on their briefs; there
is no command that converts the records back.

**Telling workers.** Set standing guidance on each project (`admin.py set-guidance
PROJECT --actor OPERATOR --file FILE`), which every worker reads at the start of a run,
with a short note such as: "Checkpoint directions are on: acknowledge or resolve other
people's instructions in your checkpoint's `directions` (see `checkpoint TASK
--directions`); a plain checkpoint no longer clears them." Point them at
[BRIEFINGS.md](BRIEFINGS.md) for the field shapes.

### Rollback of the release/liveness change

Rolling the deployment back below the kit that reads the additive `live` dimension
is **fail-open for liveness**: the older kit ignores the unknown `live` events
entirely and keeps reporting a task the environment was rolled back out of as
`deployed=passed` at its old release, with `deployed_delivery` still naming it,
until the kit is rolled forward. Its release selection likewise cannot tell that
the current environment no longer carries a task. Nothing is lost or rewritten (the
`live` events, the `lifecycle-scope` events and the deployed evidence all stay in
the native history), and no review chain is refused or needs `admin.py
void-record`: the dimension is additive for readers. The same limit applies to a
restore of pre-change data, which has no `live` facts at all. Roll forward to
recover the per-environment reading; do not "repair" it by deleting `live` events.

Validate a payload before writing. Each command is fail-closed and refuses before
any native write, and the same validator can be run with no native read or write
from the kit directory:

```sh
python3 -c "import json,sys,requirement_records as r; r.validate_payload(json.load(open(sys.argv[1])), operator=True)" record.json
python3 -c "import json,sys,requirement_records as r; r.validate_backfill(json.load(open(sys.argv[1])))" backfill.json
python3 -c "import json,sys,recovery as r; p=json.load(open(sys.argv[1])); r.validate(p,p['task'])" void.json
python3 -c "import json,sys,handoff as h; h.validate(json.load(open(sys.argv[1])))" handoff.json
```

The validators check payload shape only; each command rechecks native state
(record existence, revision ledger, key uniqueness, the allowlist) and refuses
before writing. There is no `--validate-only` flag today. The `requirement-apply`
line uses the operator form because the contributor form (default
`operator=False`) refuses an operator payload that accepts a first revision
(`operation: "draft"` with `acceptance_state: "accepted"`), while `operator=True`
additionally runs the F3 acceptance check.

Requirement records created before `requirement_records.py` (for example by
`create-child`) can be untyped, or typed `draft` although accepted; label them
with `requirement-backfill`. An accepted backfill needs an `evidence` pointer and
is refused when the newest revision comment says `draft`; accept those through
`requirement-apply` with F3 evidence, which writes a new accepted revision. A
record with no revision comments at all can instead get an accepted revision 1
via `operation: "draft"` with `acceptance_state: "accepted"` and an `acceptance`
object (operator only), so the revision number can match a published manifest.

## Backups

Run after meaningful work and before maintenance:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup example
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup example second
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup --all
```

This invokes Beads' native Dolt backup into `runtime/backups/example`. The native step is Dolt's own backup synchronization through the SQL client (`CALL DOLT_BACKUP('sync', ...)` over the loopback connection, bounded by an explicit 30-minute ceiling), not `bd backup sync`, whose fixed client read timeout of about ten seconds a large database cannot meet on a busy or stalled server; a project that carries no Dolt server metadata has no SQL coordinates and keeps the `bd backup sync` path. The password travels in the environment, never on a command line. One or more project names, or `--all` for every initialized project of the runtime, run in a single invocation; each project is backed up exactly as the single-project form does, one failing project does not stop the others, and the command exits non-zero when any targeted project's backup pair is not complete. The sync client runs in its own session/process group. A normal `SIGTERM` or Ctrl-C is turned into an error inside the critical section, so the kit runs its cleanup and then stops that whole process group before the backup lock is released: the `dolt` client and anything it spawned cannot keep writing `backups/PROJECT` after the lock is gone, the previous complete pair is kept, and the run exits non-zero. A `kill -9` (or OOM kill) of `admin.py` itself can run no cleanup at all, so that client can still finish writing `backups/PROJECT` after the lock is released — re-run `backup` for that project before relying on that generation, and prefer a normal stop. **The HTTP state pair is in every backup (kittrial-5bb.331).** Every `backup` run - a named project or `--all` - also copies the runtime's web-service state into `backups/`: `http-state.json` (users and password hashes, agents and credential hashes, memberships) as written, and `http-state.json.records.sqlite3` (idempotency receipts, stored results and the clock floor; the sessions are NOT in it, they are in the JSON document) through a CONSISTENT SQLite copy (the `sqlite3` CLI's `.backup` when the CLI exists, else `Connection.backup`), both mode 0600, both written to a temporary name and renamed. The live path resolves in order: `backup --http-state PATH`, an optional `http_state` path in `deployment.private.json` (the office config is operator-private and has no fixed home, so the deployment records the same path), then the office default `<RUNTIME_ROOT>/http-state.json` when that file exists. A runtime with none of these records `http-state absent` in the status file - not an error, and only that case: a path you NAMED (`--http-state`, or `http_state` in `deployment.private.json`) that is not a regular file (a moved file, a typo) is DEGRADED, and so is a copy with no consistent SQLite copy available (the office server runs Python 3.6, which lacks `Connection.backup`, so install the `sqlite3` CLI there). A degraded HTTP state makes the run INCOMPLETE in `backup-status.json` and exit non-zero, because the accounts and agents are exactly what a lost disk must not lose; the reason names the path and, when `backups/http-state.json` is already there, says that copy is stale and from when (it is NOT refreshed or removed, and `restore-new --restore-http-state` would bring it back). `backup-copy` carries the pair to the off-machine destination beside the completeness record, and the copy run record names the files. `restore-new` brings the pair back ONLY with `--restore-http-state`, which needs `--credentials keep` or `--credentials revoke` (no default; the command refuses either one alone, before anything is created). **Stop the web service first**: the command refuses while one runs (it takes `<RUNTIME_ROOT>/office-service.lock`, the lock `office_service.py run` holds, and it also looks for a plain `http_service.py` process, which holds no lock, serving the same `--state` or `--root`; the process check reads `/proc`, so on a host without it the lock is the only check and you must stop the service yourself), because a running service keeps its state in memory and writes it back over the restored file. On a foreground office installation (`unit: "office-foreground"` in `deployment.private.json`), stopping `office_service.py` also stops Dolt; `restore-new` detects that Dolt is not answering `SELECT 1` and the port is free, checks that the runtime has been initialized (`privileges.db` exists), starts a temporary loopback Dolt with the same spawn, `PR_SET_PDEATHSIG`, password-stripping, and shutdown rules as `office_service.py`, waits up to `dolt_startup_seconds` (optional integer 1–600 in `deployment.private.json`, default 30, shared with `office_service.py run`; invalid values refuse with `Nothing was changed.`), and stops the temporary Dolt before restoring the HTTP state and on any failure, `SIGTERM`, or `SIGINT` (if one `SIGTERM` or Ctrl-C arrives while stopping the temporary Dolt after the project is restored, `restore-new` finishes stopping Dolt, prints a notice that HTTP state was not restored, and exits non-zero; a second signal stops waiting and leaves Dolt to `PR_SET_PDEATHSIG` (`SIGKILL`); `SIGKILL` or `SIGHUP` cannot run cleanup, so `PR_SET_PDEATHSIG` sends `SIGKILL` to Dolt, leaving any `.restore-dolt-*.log`, dead `mysql.sock`, and `data/.dolt/sql-server.info` behind — `office_service.py run` removes stale `.restore-dolt-*.log` files and a dead Unix socket on start, `restore-new` removes both whenever it is about to start a temporary Dolt, and `data/.dolt/sql-server.info` is harmless so every later Dolt starts normally; a plain `restore-new` also takes `<RUNTIME_ROOT>/office-service.lock` for the temporary Dolt lifetime). It never bootstraps or sets database credentials during a restore (a never-run runtime missing `privileges.db` is refused before spawning Dolt, and if Dolt refuses the root connection it stops the temporary server and refuses with `Nothing was changed.`), and if something else already holds the database port without answering `SELECT 1` it refuses and never starts a second server. The command reads and checks the backed-up document before it creates the destination. Both files then return to the live path (mode 0600) with every session in the document REALLY revoked (`revoked: true`; a signed-out token or a session that was live at the backup does not sign in again), and every unused password-reset value revoked too. `--credentials keep` leaves the worker and agent credentials as the backup had them: one revoked since then is live again, and one issued since is not in the backup. `--credentials revoke` revokes every worker and agent credential in it (issue new ones). Passwords return to their values at the backup. Nothing is merged: an account or agent disabled since the backup comes back ENABLED, and one created since is gone; the restore compares the live state with the backup first and names both by name. Before the replace it copies the live JSON and the live records file aside, each whenever it is a file (the records file too when the JSON is gone, and the restore then says the live records file was replaced), as `<state>.before-restore-<UTC time>` and `...records.sqlite3`, mode 0600, and prints the paths, so the state it replaced is never lost; the copies hold password and credential hashes, so delete them once the restore is verified. The process check runs when the restore starts AND again immediately before the state is written, so a service started meanwhile is refused too (the project is then restored but the state is not; the one way out is to run `restore-new` again into a NEW name, as the message says; the first clone can then be retired, with `--force` when it holds issues, and its name stays reserved, because a retired name is never reused). It finds `http_service.py` and `python3 -m http_service` anywhere in a process's arguments; a renamed or symlinked copy of the script is not seen. A state named with `--http-state` or in `deployment.private.json` that has no `.records.sqlite3` beside it makes the backup degraded, because the pair is what is promised and the records copy in `backups/` would be an earlier run's. The state write runs under the termination guard: a stop leaves no temporary. A stop before the JSON is replaced leaves the live state as it was; a stop between the two halves leaves the JSON restored and the records file as it was, the notice says so, and both copies of the live pair are beside the state. A backup set whose run record (`backups/backup-status.json`) says the HTTP state was degraded is still restored, because after a host loss it may be the only set, but the restore prints that record's reason as its first line about the state and does not call it a pair. The command prints the backup time and its age - the OLDER of the file time of `backups/http-state.json` and the `generated_at` of `backups/backup-status.json`, and which one it is; a copy that lost its file times would otherwise look newer than it is - and says so when the two differ by more than a minute. If the backup set has no records file, the command says the JSON half alone was restored and that the live records file was left as it was. Without the flag a restore never touches the live HTTP state and says so in one line.

Same-host backups protect against some mistakes, not loss of the server. Arrange an ordinary scheduled, encrypted off-machine copy of completed backups using your existing backup system; `backup-copy` below is the kit's reference for the pair selection. The kit does not install a backup timer. Preserve the kit/version pins and a protected copy of deployment configuration separately; JSONL views are useful exports but are not a substitute for the native backup.

Restore drills deliberately create a new project (when the HTTP state is to come back too, stop the web service first and add `--restore-http-state --credentials keep|revoke`, see above):

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime restore-new example examplerestore
```

Every restore says from when the backup is and how old it is, and where it has that time from: `completed_at` in `backups/backup-copy-run.json` when a copy was put back and that record speaks for it, or else in `backups/backup-status.json` (in `standing` when the last run failed), or else the file time of the coordination sidecar. For a time in the future it prints a warning with the difference, and no age (kittrial-qq4o). When the record of the copy or of the backup run (see "Which record each command reads" below) says that the task files or the interviews of the project failed, the restore says so, with the reason, and ends with 4 (see [the exit codes of `restore-new`](#exit-codes-of-restore-new)): the project itself is restored, and any attachments or interviews restored with it are those of an earlier backup. With `--without-interviews` failed interviews do not count, because you chose to leave them out. It refuses a populated destination, restores status and comments, and retains original issue IDs. A coordination sidecar that belongs to another project (its requirements governance names a different project) is refused before the destination is created, like a damaged one. From the moment the destination exists until the restore has finished it carries a `.restore-incomplete` marker: a restore that stops half way leaves a project for which `backup` is refused, so `backup --all` records it failed (incomplete), `backup-status --require-complete` fails, and the notice the restore prints is true; `retire-project` moves it, marker included, and the name stays retired. The marker goes once the restore has put the tracker, the coordination files and the journals in the clone (before the merge-slot step, whose own failure notice describes a clone whose backup works), so a finished restore never carries it. The marker is honoured from this kit on: a leftover of a restore stopped by an older kit, or one killed (`kill -9`) between creating the destination and writing the marker, carries none and still passes the gate, so retire such a leftover by hand. The native restore is Dolt's own restore through the SQL client (`CALL DOLT_BACKUP('restore', '--force', 'file://.../backups/SOURCE', 'DEST')` over the loopback connection, bounded by the same explicit 30-minute ceiling as `backup`), not `bd backup restore`, which has the same fixed client read timeout of about ten seconds as `bd backup sync`: a 588 MB backup failed under `bd backup restore` at exactly 10 s (`i/o timeout`, `invalid connection`) and takes about a minute through the SQL client. The client runs in its own session/process group with the password in the environment, never on a command line; a normal `SIGTERM`, Ctrl-C or the ceiling stops that whole process group before the source's backup lock is released. Because bd does not run the restore, the kit then performs the one step `bd backup restore --force` would have performed itself: it writes the restored database's `_project_id` into the destination's `.beads/metadata.json` (every other key is kept), so bd accepts the restored project instead of refusing it with `PROJECT IDENTITY MISMATCH`; a backup that records no project identity leaves the file unchanged, as bd does. The command prints `Restored backups/SOURCE into DEST through the Dolt SQL client in N s.` and, when the identity changed, the identity it adopted. A destination with no Dolt server metadata in `.beads/metadata.json` has no SQL coordinates and keeps the `bd backup restore` path, as `backup` keeps `bd backup sync`. The native restore also carries the source project's recorded backup target, so `.beads/dolt-backup.json` and the restored `dolt_backups` row would still name `backups/SOURCE`; `restore-new` re-points the destination at `backups/DEST` immediately after the restore, and `backup` refuses (before any native command) a project whose recorded target is not its own `backups/<name>`, naming the recorded URL and the expected directory, so a clone that was never re-pointed cannot overwrite the source project's backup directory. A clone restored before that re-point existed (or whose re-point failed) is repaired in place with `admin.py backup-repoint DEST`, which runs `bd backup init backups/DEST` under the kit environment and verifies both `.beads/dolt-backup.json` and the `dolt_backups` row before reporting success; do not run a bare `bd backup init` (it fails without the kit environment, `Error 1045 Access denied for user root`) and do not re-run `restore-new` onto an existing name (it is refused and would discard the clone). Re-pointing moves no data: if the clone was ever backed up while still mis-pointed, the SOURCE project's `backups/SOURCE` may hold the clone's data, so back the SOURCE project up again before relying on that backup. Inspect records and comments before any cutover. The clone also keeps the source's issue prefix, and with it the source's merge slot `SOURCE-merge-slot` (bd names the slot from the prefix, not from the project name); bd's `merge-slot` commands, the host's `merge-slot-report` and, from kittrial-5bb.463, the web merge-slot page and a coordinator's task assignment all read that row. Before kittrial-5bb.463 the web service looked for `DEST-merge-slot` instead, so on a clone of a project that had a slot the merge-slot page and every assignment answered 503 ("cannot be read") while the host report said healthy; the slot itself was never wrong and nothing needs repairing once the service runs this kit. Checkpoint activity cursors name the project they were taken in, and `restore-new` gives the project a new name. From kittrial-5bb.131 a kit compares a retained checkpoint's cursor under the project it names, so a restored task whose content has not changed reads as current, as it already did on `work --mine`, and real activity after the restore is still reported as newer activity. Because current no longer prompts for it, `brief` says where such a checkpoint was taken (kittrial-5bb.136): `checkpoint.taken_in_project` names the source project, the text form adds `Checkpoint taken in project: NAME`, and the next action starts with `CHECKPOINT FROM PROJECT NAME:` asking you to confirm the history before relying on it. The name comes from text a checkpoint writer supplied, so it is shown only when it is a project name (2-24 lowercase letters and digits, beginning with a letter); anything else shows as `(unrecognised project name)` (kittrial-5bb.142). A kit before kittrial-5bb.131 makes every retained checkpoint read as newer activity after a rename (STALE CHECKPOINT in `brief`), even when native task bytes are unchanged; that is a scope change, not proof of a new comment. On such a kit, reconcile the restored history and write a fresh checkpoint under the destination name before trusting its next action. Cursors are written the same way by every kit, so mixed kits read each other's checkpoints. Do not run both copies as live coordination trackers. A complete host-loss recovery requires reinstalling the pinned kit on a replacement host, placing the saved backup and its coordination sidecar under its backups directory (with timestamps preserved, see below), using restore-new, verifying it, then updating client project/host settings. If `restore-new` refuses because no copy of the coordination sidecar can be used, first look for an intact copy of the pair, for example in your off-machine copies. Run `backup-authority SOURCE` to see what each copy says. Use `--without-coordination` only when the native tracker data alone is acceptable, then reconcile sessions, handoffs, requests and merge context by hand. No manual restore through the SQL client or edit of `.beads/metadata.json` is needed at any project size: `restore-new` does both. Re-grant operators and verifiers deliberately afterwards (the restore reports them as NOT restored), and take a fresh `backup` of the restored project before relying on it. A separate-deployment drill exercises backup transfer; actual replacement-host outage recovery remains an operator exercise.

#### Exit codes of `restore-new`

| Code | Meaning |
|---|---|
| 0 | Everything is restored, with every re-grant asked for. |
| 3 | Everything is restored, but the operators or verifiers asked for with `--restore-operators` or `--restore-verifiers` were not granted again. |
| 4 | The project is restored, but a part of its backup failed or could not be placed: the task files, the interviews, or task files that do not match their manifest. The last lines name each part and the reason (`failed part of alpha: task files (...)`). This wins over 3; the lines then name both. |
| 1 | Everything else: the restore failed or was refused. (2 is a wrong command line, and 128 plus the signal a stop.) |

These are not the codes of `backup`, where 3 is a failed part ([What makes a run incomplete](#what-makes-a-run-incomplete-and-when-it-is-too-old)). `orc.sh take-over` stops after 4, names every project and part, and goes on with `--accept-failed-parts` (office-install/README.md).

### Files attached to tasks: backup, restore, verify, purge

Files attached to a task (kittrial-5bb.370; the routes are in [HTTP deployment](HTTP_DEPLOYMENT.md#files-attached-to-a-task-over-http))
live in `projects/NAME/.task-files/`: the bytes under their sha256, and the host journal under `records/` that makes a
file attached. They are not in the tracker and not in the coordination sidecar.

- **Backup.** Every `backup` run also mirrors that folder into `backups/NAME.task-files/`:
  - It copies every stored file a record still names and every journal entry. Orphans and unfinished uploads are not
    copied.
  - It copies incrementally: a file already there is kept. The backup follows the project: a file purged there, and
    its entry, leave the backup at the next run (keep older backups elsewhere if a purge must be undoable).
  - It hashes and copies outside the project's lock, which it takes only to read the journal and to finish, so
    uploads and records go on meanwhile.
  - A journal file that cannot be read as an entry is said on stderr; the backup then keeps the last good copy of it
    (and of the file it names) and removes nothing from the backup folder until it is repaired.
  - Each file is re-hashed while it is copied. One that no longer matches its name is NOT copied, and the run says so
    on stderr (`task files of NAME: NOT backed up: ...`). Run `task-files verify` then.
  - `manifest.json` (each file's sha256 and bytes, each journal entry's digest) is written last. A folder without one
    is a backup that did not finish. The manifest proves the copy is whole and unchanged since the backup wrote it
    (integrity); it is not signed, so it does not prove who wrote it: keep the backups where only operators can write.
  - The run prints the size (`task files of NAME: 3 files, 12.4 MiB`), and the status file records it under
    `task_files`. A failure here is said, leaves the project's tracker backup complete, and makes the RUN incomplete:
    `backup` then ends with 3 (kittrial-qq4o; see [What makes a run incomplete](#what-makes-a-run-incomplete-and-when-it-is-too-old)). Damaged
    or lost files make the project `degraded` instead, and their number is said every time. Plan disk space for the backups to
    grow by the files' size; the per-project limit (`task_files.max_project_bytes`, 2 GiB) bounds it.
  - The coordination sidecar is untouched, so an older kit's restore of it works as before.
- **backup-copy** carries `NAME.task-files` beside the pair.
- **Restore.** `restore-new SOURCE DEST` checks every file of `backups/SOURCE.task-files` against its manifest BEFORE
  any is placed, then copies the set into the new project (`Task files restored: N files, SIZE`).
  - A backup whose files or entries do not match is not placed at all. The project itself is restored, the command
    ends with exit status 4, and its last lines say what did not match.
  - A backup WITHOUT the folder (made by an older kit, or a copy that lost it) restores as before, with one line
    saying that the file records the task history holds now report the stored file as missing.
- **Verify.** `admin.py task-files verify PROJECT` re-hashes every stored file a record needs. It names each file that
  does not match its name, has another size than its record, or is missing, and each journal file that cannot be
  read as an entry (not JSON, a field this kit does not know, a link); it exits 1 when there is one. It also counts
  orphans (stored files no record names; none are named while a journal file cannot be read) and unfinished uploads
  older than a day. It hashes outside the project's lock, holding it only to read and to confirm what it found.
- **Purge.** `admin.py task-files purge PROJECT --closed-before YYYY-MM-DD --actor OPERATOR [--reason TEXT] [--dry-run]`.
  - The actor must be on the operator allowlist.
  - Run `--dry-run` first: it lists what would go and removes nothing.
  - It removes the stored bytes of withdrawn files, of files on tasks closed before the date, of orphans older than a
    day, and of unfinished uploads older than a day. It NEVER removes a file that a live record of a task not closed
    before the date still needs, on that task or any other task; those are listed as kept. A deleted task (no row
    in the tracker) is never purged: only rows closed before the date are.
  - It refuses to purge anything while a journal file cannot be read as an entry (`task-files verify` names it):
    that file may be the only record of bytes that would otherwise look unneeded. Repair or remove it first.
  - It reads the tracker's rows and runs under the project's lock, and refuses a `.task-files` that is a symlink (or a
    junction on Windows). A stored file under a linked folder is never removed, and its entry is not marked.
  - A purged record is marked `purged: {by, at, reason}`: the task's file list and a download say "purged by an
    operator on DATE", and the history comment is untouched.
  - It writes to `.task-files/audit.jsonl` an intent line BEFORE anything is removed (what it will remove and mark),
    then a result line: who ran it, the date given, every file removed and why, what was already gone, what failed
    and what was kept. Each file is tried on its own, so one that cannot be removed is named (exit 1) and the rest go
    on; the result line is written even when the run stops part way. An entry is marked purged only when its bytes
    are gone. Deleting evidence is the operator's decision; nothing is purged automatically.
- **Rollback boundary (design 6).**
  - An older kit neither reads nor changes `.task-files` or `backups/NAME.task-files`; the task's file records show
    in history as ordinary comments.
  - Backups made by an older kit while rolled back leave the folder out. Before a rollback, back up with this kit
    (or copy `projects/NAME/.task-files/` by hand), and again after the upgrade back.

### Coordination journals and interrupted recovery

**Plan backups around lifecycle corrections.** A project that carries native
lifecycle correction comments (a `.lifecycle-voids` family) cannot be restored from
a backup that omits that family, and there is **NO override**: `restore-new` refuses
it and retains an incomplete-restore marker, with or without
`--without-coordination`, so the destination reads UNKNOWN and cannot itself be
backed up. Take a **complete** VOID-capable backup for a project before its first
correction is written: a native backup taken earlier carries no family, and an older
kit's backup never carries one. On the refusal, preserve the destination and restore
a complete VOID-capable backup into an unused one; do not delete the marker to make
the partial restore look done. An operator cannot force the family-less case, by
design: silently restoring with every correction read UNKNOWN would hide exactly the
evidence the family exists to keep. See
[Lifecycle event audit and host corrections](#lifecycle-event-audit-and-host-corrections)
for the family, the switch and the abandon command that closes an incomplete cut.

**Rollback to the released F0 kit (04ed25d), exactly.** Rolling a host back to the
released kit is supported for a project **while that project holds no abandonment
record**. The abandonment store `.lifecycle-void-abandons.json` is not a family
member and no version of this kit writes one into `.lifecycle-voids/`, so 04ed25d
reads the family (a schema-version-1 `void`/`retract` journal) unchanged and its
backup of such a project works. Once an abandonment record exists, 04ed25d:

* reads every lifecycle fact of the project **correctly** - `brief`, `work`,
  `review`, `lifecycle-audit` and `lifecycle.py list --journal` do not fail with
  `lifecycle-void-journal-unreadable` and do not call the family `damaged`; an
  issued void is still honoured, and a void or retraction of another event is still
  accepted;
* reports BOTH the abandoned native correction comment and the abandonment's OWN
  native comment as `incomplete` (`native-correction-without-host-entry`), because it
  cannot know the abandonment store, and an offline read of that export names their
  events `lifecycle-corrections-not-consulted`;
* **cannot back up or restore that project**: `backup` refuses it (its own rule that
  a native correction comment must have a host family entry), and `restore-new` of a
  backup that carries the abandonment store is refused as an invalid coordination
  backup path. Backups this kit took **before** the first abandonment carry no
  abandonment store and are unaffected.

Procedure before rolling a host back to 04ed25d, in order:

1. `lifecycle-audit PROJECT` on the running kit: if `abandoned_correction_count` is
   not 0 for a project, that project is not rollback-clean. Do not delete
   `.lifecycle-void-abandons.json`, the abandoned native comment, the abandonment's
   own native comment or the family to make it look clean: deleting the store
   re-reads as `incomplete` and deleting a comment destroys evidence.
2. Take a complete backup with the *current* kit for every project you intend to
   roll back, and keep a copy of the abandonment store and the family outside the
   runtime. The rolled-back kit cannot take that backup itself afterwards.
3. A project with abandonments may still be **restored** by 04ed25d into an unused
   destination from an older complete backup whose native generation predates the
   abandoned correction comment (the manifest's `native_corrections_sha256` must
   match the restored data). That destination then carries no abandonment and is
   rollback-clean; it is a copy, not the live project. This step is exercised by
   `tests/test_lifecycle_voids.py` (`ReleasedKitTests`): the released kit's own
   `restore_files` installs the older generation into an unused destination and the
   destination reads rollback-clean. (Older backups are made with
   `admin.py backup PROJECT`; the `.lifecycle-voids-manifest.json` it must match is
   the entry of that name inside `backups/PROJECT.coordination.json`.)
4. If a live project with abandonments must run on 04ed25d, accept that its backup
   and restore stay refused until the host is upgraded to a kit that reads the
   abandonment store. Roll **forward** to reconcile it; there is no override.

**The "an abandoned correction is final" rule does NOT hold across this rollback.**
04ed25d cannot see the abandonment store, so it reads the abandoned native comment
as an ordinary incomplete correction and ACCEPTS the exact retry of an operation
this kit abandoned (`lifecycle-event-void` with the abandoned operation id returns
0 and writes a void that reads in-effect on the older kit). This is the one stated
rule that a rollback loses: while the host runs 04ed25d, an abandoned correction can
be put back into effect. Treat the rollback as a decision to re-open the abandoned
corrections, or reconcile them before rolling back; do not roll back a project whose
abandonments must stay final.

**What an operator sees after coming back up to this kit.** Upgrade (roll forward)
and read the project again. No repair command and no deletion is needed, because the
case is defined and non-damaged:

* the re-opened correction's void reads `in-effect` and its event reason is `voided`;
  the void in effect wins;
* the abandonment row reads `superseded` and names the later host entry that
  re-opened it in `superseded_by` (`duplicate_host_entry` is true and
  `superseded_abandonment_count` counts it);
* `correction_status` reads `complete` with `incomplete_correction_count` 0, and
  `backup` succeeds again; the exact retry of the re-opened operation now reconciles
  with the entry already in effect instead of being refused as abandoned;
* retracting the re-opened void does not clear this reading - the abandonment stays
  `superseded` by the host entry - and needs the normal `lifecycle-event-retract`
  with a fresh key.

A **hand-added duplicate** of the abandonment is told apart here: it has no
abandonment comment of its own by its operator, so it stays `damaged` (the proof rule
above) and the backup keeps refusing. The evidence is the retry-and-return run in
`tests/test_lifecycle_voids.py`
(`ReleasedKitTests.test_the_released_kit_reopens_an_abandoned_correction_after_a_rollback`,
which loads the released kit's own `apply` beside this kit's refusal and then reads
the live project with this kit).

**Rollback to a release that KNOWS the abandonment store but not the own-comment proof
(beca5d6, the release current at the second review, and 987cd50, the release at this
revision's base).** Both releases read `.lifecycle-void-abandons.json`, but they pair an
abandonment with the CUT comment it closes; this kit pairs it with the abandonment's OWN
native comment. On a project that holds THIS kit's abandonment comments they therefore
cannot pair the new store records with their comments. What an operator sees, exactly
(each release was run for this revision, and `tests/test_lifecycle_voids.py`
`OlderReleaseRollbackTests` runs them again from history):

* the family still reads: `lifecycle-void-journal-unreadable` is NOT reported and
  `lifecycle.py list --journal` exits 0;
* `lifecycle-audit PROJECT` reads `correction_status` `damaged`: the abandonment row
  reads `damaged` with `lifecycle-void-journal-mismatch`, and the cut comment it names
  reads `incomplete` - the older reader cannot see that the new store record belongs to
  that comment;
* the event that abandonment names reads UNKNOWN with reason
  `lifecycle-void-journal-mismatch`; events it does not name are unchanged;
* `backup` REFUSES the project (`Lifecycle VOID backup does not bind the native
  target/comment generation`);
* a `lifecycle-event-void` of ANOTHER event is still accepted: the family itself is
  still a schema-version-1 `void`/`retract` journal.

This is the same class of limit as the 04ed25d case above, with different evidence:
04ed25d cannot see the store at all, so it reads BOTH the cut comment and the
abandonment's own comment as `incomplete` (`native-correction-without-host-entry`) and
also refuses the backup. Neither release can be the rollback target for a project that
holds this kit's abandonments.

What to do: roll **forward** to this kit, where the same project reads `abandoned` with
`correction_status` `complete` and the backup runs again. Do not delete the abandonment
store, the abandonment's own comment, the cut comment or the family to make an older kit
read clean: deleting the store re-reads the cut as `incomplete`, and deleting a comment
destroys the evidence that the correction never took effect. A project with NO
abandonment record is rollback-clean for all of 04ed25d, beca5d6 and 987cd50.

Session registrations in `.sessions.json` are included in the coordination sidecar, alongside the private project onboarding entry point. Restore with a kit version supporting these records. Preserve original actor IDs for resumed workers; do not create a second live authority from a restored registry.

**Record journals and the shared slice 0.** The reference catalog, requirements-gathering and capability-index designs each keep an idempotency journal: `.reference-requests/`, `.proposal-requests/` and `.capability-requests/`. This kit writes none of them, but it treats them as a tolerant reader:
- **Backup:** it backs them up when they exist.
- **Validation:** it validates every receipt with the frozen schema (a 64-hex `sha256`, a known `status`, and optional `actor`, `id`, `revision` and `acceptance`; unknown keys are kept). A malformed receipt refuses the backup before the native sync, and refuses the restore before its first write.
- **Restore:** it restores them with the project.

Restore compatibility, exactly:
- **Backups containing the journals:** a backup with any of the three journal paths restores only with `admin.py` at this kit or later. It can run from a checkout.
- **Older kits:** any kit older than this one refuses the whole restore of such a backup, before writing anything.
- **Older backups:** this kit restores backups made by older kits normally. Those backups carry none of the journals, so at most idempotency receipts are missing.

This kit is therefore the oldest one a deployment may roll back to once any of those records exist.

**Open items, owner questions and decisions: slice 0 (kittrial-5bb.126).** This release adds the names of `docs/OPEN_ITEMS_DECISIONS_DESIGN.md` and nothing that writes them. It changes behaviour in exactly two ways:
- **Raw record comments:** a raw `bd comments add` whose body starts `Kind: open-item-v`, `Kind: item-resolution-v`, `Kind: owner-answer-v` or `Kind: coordinator-decision-v` (any version) is refused, like every other record prefix. Such comments, if any exist, are hidden from the shared surfaces; an item anchor (a row labelled `open-item` that carries an item, resolution or answer record) is hidden; a decision issue stays visible and only its record comment is hidden.
- **Labels:** every `open-item:` label is reserved: no contributor adds, removes or replaces one on any row. The exact label `open-item` stays an ordinary label.

It also names two journals, `.open-item-requests/` (a receipt journal, validated and counted as a reservation like the three above) and `.owner-answers/` (the host-issued journal, validated by its own entry validator like `.integration-reverts/`, with the fixed entry shape of the design's §11.2.1). No kit writes either yet, and a backup collects each only when its directory exists, so a backup taken by this kit is restorable by the previous kit exactly as before.

Rollback and restore, exactly:
- **Older kits cannot restore such a backup at all.** Once a backup carries either journal, every kit before this one:
  - refuses its `restore-new` with `ValueError: Invalid coordination backup path`, and leaves nothing behind;
  - refuses `restore-new --without-coordination` of it too, so not even the native data can be restored with an older kit;
  - takes its own backup of a project that has the journals without error and **silently leaves both journals out**, so that backup no longer carries them.

  The way out is to restore with this kit or a newer one (`admin.py` from a checkout is enough). Nothing creates either journal until open-item writes are turned on in a later release, so with writes off none of this can arise.
- **This kit:** a malformed `.owner-answers/` entry or `.open-item-requests/` receipt refuses the backup before the native sync and the restore before its first write.
- **The four kinds are not void targets yet:** `void-record` refuses them as an unsupported target kind, as before, until the release with their reader.

At deploy time, list the projects that already use an `open-item` label: `python3 admin.py --root RUNTIME open-item-label-check [PROJECT...]`. It reads each initialized project once (no lock, no write), prints JSON naming every row carrying `open-item` or an `open-item:` label, and exits 1 when any project uses one or could not be read. A project whose `.beads/metadata.json` does not record the Dolt server coordinates is reported unreadable and bd is not run for it: bd would otherwise create an embedded database inside the project and list nothing. A project that uses such a label must choose another label for its own use before open-item writes are turned on for it; the later release that adds the switch refuses it.

**Requirement proposals: triage runs on the host.** A contributor submits a proposal through the client (`proposal submit`). Everything that rests on operator authority is a host command, because over SSH the actor is self-declared: `proposal-review`, `proposal-decide` and `proposal-settings` above. A stored settings record counts only when its native author is on the operator allowlist, and a stored disposition when its author is on the allowlist or is an HTTP account (the web service wrote it for a member with `reviews.approve`, see [HTTP deployment](HTTP_DEPLOYMENT.md#requirement-proposals)); removing an operator makes their dispositions inert (the proposal reads its earlier state) and re-adding them restores it.

- **Session-start step: map the coordinator before its first disposition.** The no-self rules compare people, not actor strings, so an unmapped actor is refused with "map this actor first". A new coordinator session brings a new `session-<uuid>` actor: after it registers, run `admin.py proposal-settings PROJECT --actor OPERATOR --map-actor session-<uuid> --to person:<name>`. To map a person once for all their sessions, use `--namespace <name> --to person:<name>`: it matches every session registered under `<name>`, `<name>/...` or `<name>-...` (see the name with `session show ACTOR`). A host operator who has no session, such as `james`, is matched by a namespace equal to that actor name.
- **An owner decision needs two people.** The decider must be a different person than the coordinator who escalated, and neither may be the proposal's submitter. A project with one allowlisted operator cannot both escalate and decide over SSH.
- **Deciders.** `--add-decider IDENTITY` lists who an escalation may name. With none configured, an escalation may name any durable identity.
- **Incorporating.** After the owner approves, draft the requirement revision through the ordinary `requirement` action, accept it with `requirement-apply` when it is ready, then record `incorporated` with `proposal-review`. A draft incorporation is allowed; `work` counts it as `incorporated_unaccepted` until the requirement is accepted.
- **Attribution is not authentication.** `identity: verified` on a proposal means the native author of every revision maps to its `person:` submitter, or wrote it through the web service as its `account:` submitter. Nothing is authorized by it. Only the submitter revises: an actor that does not resolve to a `person:` submitter is refused, whatever `submitter` its payload repeats; an unmapped contributor can still revise a proposal whose every revision they wrote. A proposal with an `account:` submitter is written and revised only through the web service.
- **`proposal mine --submitter IDENTITY` is a declared query over SSH**: it lists every proposal that names the identity, verified or not, and each item says which. On the web, "my contributions" lists verified proposals only.
- **An operator with a web account** maps the operator actor to the account: `proposal-settings PROJECT --actor OPERATOR --namespace OPERATOR --to account:usr_<id>`. Otherwise the no-self rules see two people. The mapping does nothing else: the operator actor still cannot revise the account's proposals or submit proposals that read as the account's. A namespace shaped like an account or agent id (`usr_...`, `agent_...`) is refused, and `operators add` refuses such an id.
- **Coordinator text is readable over SSH.** A reason, a question and an escalation question are filtered on `proposal get` and `list` by the declared actor, and `proposal mine --submitter IDENTITY` returns them to whoever names that identity. Both are self-declared over SSH, so anyone with endpoint access can read them. Do not put secrets in them.
- **Nobody reviews their own proposal.** The check compares the reviewer with the declared submitter and with the actor that wrote revision 1, so submitting under another person's name does not open a self-review.
- **Only a real settings record makes a settings anchor.** A task that merely carries the label `contribution-settings` is ignored by every reader and by `proposal-settings`.
- **Incorporating against a draft that was accepted later.** Link the revision the proposal landed in. If that content has since been accepted, record `acceptance_state: accepted` with the `acceptance_decision_id` of the revision that accepted it. If a later revision changed the content, the link reads `draft` and `work` counts it as `incorporated_unaccepted`: link the newer revision in a new proposal's incorporation instead.
- **Removing an operator reverses what they recorded.** `operators remove` (below) prints, before it acts, the proposals whose state changes and the projects whose contribution settings change.
  - A proposal the removed operator decided reads its earlier trusted state again, and no new disposition can be recorded on it while the ledger and the trusted state disagree.
  - If the removed operator wrote the first settings record, every later record in that chain stops counting: the actor map and the deciders read empty and triage stops. Enter them again with `proposal-settings`; the new record starts a fresh chain on the same anchor.
  - Re-adding the operator restores both. There is no other repair yet: `void-record` accepts reference and capability records (kittrial-5bb.74), but not proposal or settings records. Until then the submitter can submit a new proposal that supersedes the stuck one.
- **After a restore,** re-check `operators list` and `proposal-settings` before recording anything: both the allowlist and the actor map decide what counts.

**Acceptance evidence trusts the comment's native author.** A reference or capability entry
reads accepted (or superseded) when its acceptance evidence comment was written by an actor on
the operator allowlist, or through the web service by a member holding `coordinate` (`usr_<16hex>`
or `agent_<16hex>`, see [HTTP deployment](HTTP_DEPLOYMENT.md#reference-and-capability-records-over-http)).
Over SSH a comment's author is the actor the caller declared, so what stops a contributor
writing such a comment is the reserved-prefix guard (the shared slice 0) and the endpoint's
refusal of the `usr_`/`agent_` actor namespace without a verified web authority block, not the
author field alone.

- **Residual risk.** A `Kind: reference-acceptance-v1` comment written on a kit older
  than the shared slice 0, or during a rollback below it, under an operator's actor
  name, would read as a real acceptance. The same applies to the other record kinds.
- **Why acceptance is not bound to the host receipt.** Reading an accepted entry must
  not depend on a local journal: a restore may lose `.reference-requests/`, and the
  evidence comment has to remain the authority. Likewise, an acceptance, retirement or
  capability verification written by a web coordinator stays live if that member's role or
  agent grant is later removed; removing the role or grant stops their next write (`403`).
- **Before the first use of the catalog on an installation,** and after any rollback
  below the shared slice 0, scan each project for record comments that no writer of
  this kit made. Save `bd export --all` for the project as `export.jsonl`, then run:

  ```sh
  python3 -c "import json,sys;K=('Kind: reference-','Kind: requirement-proposal-','Kind: proposal-disposition-','Kind: contribution-settings-','Kind: capability-');[print(r['id'],c.get('id'),c.get('author'),c['text'].splitlines()[0]) for r in map(json.loads,sys.stdin) for c in r.get('comments') or [] if isinstance(c.get('text'),str) and c['text'].startswith(K)]" < export.jsonl
  ```

  It prints nothing on a project that has never used the catalog. Any line it prints
  on such a project is a comment to investigate before you rely on the catalog. A
  malformed one can be voided ([reference and capability records](#reference-and-capability-records)).
  A well-formed one reads like a real record, so `void-record` refuses it: supersede it
  with a newer accepted revision, or retire the key.
  The coordinator ran this scan on all seven live projects on 2026-10-02 and found none.

A row is hidden as a record anchor only when it carries one of the labels `reference`, `proposal`, `contribution-settings` or `capability` **and** a v1 record comment of the same family. A project's own task that merely uses one of those words as a label (for example jjbp-j03.20's `proposal`) stays visible and editable. The endpoint also refuses a raw `bd close`, `bd reopen` or `bd update --status` aimed at a record anchor (kittrial-5bb.92): an anchor's status belongs to its record operations, and a status change through the raw path is refused before the native write.

**The `verifiers` list.** The deployment configuration may carry a `verifiers` list beside `operators`. It is a second, narrow deployment-wide authority: an actor on it may run `admin.py capability-verify`, and readers then count that actor's capability checks as `verified`. It grants nothing else. Keep it empty unless a host-side verifier other than an operator exists; the coordinator's integration step verifies as an operator.

- **One authority source.** `deployment.private.json` is the only source. A shell `ORCHESTRA_VERIFIERS` that disagrees with the file is refused by `verifiers add`, `verifiers remove` and `capability-verify`; it is never read as authority. Entries are actor identities (letters, digits, `_`, `.`, `-`), so an `account:` value can never be a verifier.
- **Revocation.** `verifiers remove ACTOR` requires `--confirm-revoke`. Afterwards every check that actor recorded reads `reported`, and drift that only their passes had cleared reappears. Nothing is deleted: re-adding the actor restores the reading. An actor who is also an operator stays trusted.
- **Backup and restore.** Each project's coordination sidecar records the list beside `operators`, for information. `restore-new` never re-grants it on its own. When the backup records verifiers this host does not list, the restore prints them, says they were **NOT** restored, and their checks read `reported`. Re-grant one with `verifiers add ACTOR`, or pass `--restore-verifiers` to re-establish the whole recorded list. `--restore-operators` does not re-grant verifiers.
- **One caller can fill the failing-report pool.** Every contributor posting through the endpoint is `unverified` until SSH actors are bound to people (kittrial-5bb.68), so they share one pool of 5 open failing reports per project. One caller can fill it, and then every other contributor's failing report is refused, naming the cap, until those failures are cleared. To clear them, an operator or listed verifier records a passing check at an integrated commit for each drifted capability (`capability check --payloads`, then `capability-verify`); `capability list` shows which ones read `drifted`. If the reports are noise, that pass is still the way to clear them, because a report is never deleted.
- **Integration step.** At the integrated commit, in a clean checkout: `capability check --repo . --payloads payloads.json`, then on the coordination host `admin.py capability-verify PROJECT --actor OPERATOR --file payloads.json`. The payloads file is created private (mode 0600) and is never written through a symbolic link. Drift clears only on such a verified pass at a commit the project's lifecycle evidence records as integrated; a reverted integration does not count. **The payload file is generated from the records, not kept by hand:** with no `--key` the client writes one payload for every accepted or draft capability the endpoint holds **whose check the checkout can decide** — a record whose pointers are all `unknown` gets none and reads `not-recordable` — so a record added since the last release is covered with no edit. The release is not finished until `capability-verify` passes for every accepted entry; a failing **draft** does not fail the release, but it is listed in the release record with its key, the pointers that did not resolve and an owner. A delivery carries its capability proposal payload as a file named in its contribution summary, and the coordinator writes it into the index only after the delivery is integrated (kittrial-5bb.179).
- **Rolling back below this kit.** An older kit keeps every record, hides them as before and simply reports no `verification`. It never rewrites or removes `views/CAPABILITIES.md`, so after a rollback delete `projects/PROJECT/views/CAPABILITIES.md` by hand; otherwise the last page rendered stays readable through `view` with its old export stamp.

`add-project` initializes the project, provisions its merge slot (idempotently) and performs an initial backup, so a freshly provisioned project can run `merge-create`/`merge-check`/`merge-acquire` without a manual slot setup. A project whose slot is missing refuses `merge-check`/`merge-acquire`/`merge-release` with an error naming the `merge-create` operation, which is the manual repair. `backup` captures both the native backup directory and `backups/PROJECT.coordination.json`. The sidecar preserves pending child-request reservations and merge context outside Dolt. Keep this pair together. A pending marker is written before synchronization and becomes complete only after native sync succeeds; restore refuses an incomplete sidecar.

**A project without a healthy merge slot (kittrial-5bb.202).** Three ways of making a project can leave it without one: a plain `bd init` (a tracker the kit did not provision), a `restore-new` whose source database predates the slot (the native restore replaces the clone's rows), and a project made before the slot was provisioned when `merge-create` was never run. The kit closes the ones it controls: `add-project`, `finish-project` and the web creation path provision the slot, and `restore-new` provisions it idempotently after the native restore and after the coordination sidecar and the operation journal are restored, so a failure of that step leaves only the slot to mend (kittrial-5bb.202 rev-3). For the rest, the read-only `admin.py --root RUNTIME merge-slot-report` lists every initialized project whose slot is missing, damaged or cannot be read, and the web set-up page lists a missing or damaged slot as a step. Both name the `merge-create` coordination operation, which is the repair. What issuing a worker credential answers depends on the case, exactly: a **missing** slot -- rows that came back without the slot row, or a readable tracker with **no rows at all** (a plain `bd init`, whose `bd export --all` exits 0 and prints nothing) -- answers 503 `merge_slot_missing` and names `merge-create`, never the transient sentence; a **damaged** slot is not a refusal at all (the row is there, so issuing a credential still answers 201, as on main, and the report and the set-up step list it so `merge-create` can repair it); and a tracker that **cannot be read** (its database dropped, its Dolt server stopped, `bd` failing, or no server coordinates recorded) keeps the transient 503 `unavailable`, "try again shortly", which a retry can mend.

**A sidecar that exists but cannot be used (kittrial-5bb.152).** `restore-new` decides from the coordination sidecar before it creates anything:

- **A copy is usable** (the canonical sidecar, else the last-complete copy described next): it restores from it.
- **No copy exists at all** (a legacy backup): it restores exactly as before. It says outstanding requests and merge context need reconciling.
- **A copy exists but none can be used:** it refuses with exit status 1 and `Incomplete coordination backup: no copy of the coordination sidecar of backup SOURCE can be used (...)`. Each copy is named with why it cannot be used: pending, not JSON, not a schema-1 sidecar, a directory, a FIFO or device, unreadable, or a symlink. This includes the case where the canonical sidecar is missing and only a damaged last-complete copy remains. Before kittrial-5bb.152 that case was restored as legacy: exit 0, with no sessions, handoffs, requests, merge context or recorded operators, and nothing said so.
- **`--without-coordination`** restores such a backup's native tracker data alone, as the refusal suggests. Its operation-journal snapshot is restored as before when there is one.
  - Its last lines say what was NOT restored: the coordination records, and the operators and verifiers the backup records (never compared or re-granted). They also say whether the operation journal was restored.
  - The flag is refused for a backup whose sidecar is usable (it would drop restorable data).
  - It cannot be combined with `--restore-operators` or `--restore-verifiers`.
  - On a truly legacy backup (no sidecar copy at all) it changes nothing, and its last line says so: there was nothing to leave out (kittrial-5bb.157).

**A directory where a sidecar copy belongs (kittrial-5bb.157).** `backup` refuses before it writes anything, and leaves the directory and the pair as they are. This applies to `backups/PROJECT.coordination.json` and `backups/PROJECT.coordination.last-complete.json` alike. The message names the directory and says to move it out of `backups/` and run `backup` again. It is not a file this kit writes, so the kit never replaces or deletes it: it may hold something an operator put there. Before kittrial-5bb.157 the run ended with a raw `Is a directory` error. The refusal is for a REAL directory: a symlink to a directory is not refused, and the next `backup` replaces the link with the regular sidecar it writes and leaves the directory the link pointed at alone (kittrial-5bb.160 item 2). "The pair was not touched" is true, but it is not the whole story: `restore-new` reads the canonical copy first, so while a directory sits at `backups/PROJECT.coordination.json` only the durable `backups/PROJECT.coordination.last-complete.json` keeps the project restorable; if that durable copy is missing or also unusable, the project has no usable sidecar until the directory is moved out (kittrial-5bb.160 item 3).

`backup-authority` reaches the same answer, refusal or legacy outcome as `restore-new` for every combination of the two copies. The last complete sidecar is also kept as `backups/PROJECT.coordination.last-complete.json` before that marker replaces it, and is put back if the run fails or is interrupted, so one failed run never destroys the previous restorable pair; `restore-new` serves the canonical sidecar when it is complete and falls back to that durable copy when it is not. The operation-journal snapshot (`backups/PROJECT.http-operations.sqlite3`) is staged during the run and promoted only after the native sync and the new complete sidecar are durable, so the snapshot a restore replays always belongs to the same generation as the Dolt native backup and the complete sidecar: a run that fails after an acknowledged write leaves the previous snapshot in place, and the un-synced operation is not replayed from a restored journal. When `restore-new` cannot use the canonical sidecar it prints that it is using the durable last-complete copy and that the restored journal snapshot belongs to that generation; if a promotion after a successful sync fails, the new complete sidecar is kept rather than rolled back beside the new native directory. The complete sidecar also records a stat-only manifest (relative path, size and mtime) of the native backup directory as that generation finished, and `restore-new` recomputes it before any coordination or journal write: when the directory no longer matches, it prints a loud WARNING that the restored Dolt may hold effects whose receipts the restored journal does not have (an interrupted or killed run can leave the native directory partly rewritten while the restore serves the previous complete pair) and to take a fresh backup before relying on that pair. A sidecar written before the manifest existed records none, and the restore says the check could not be performed instead of calling the pair clean. Backup and restore serialize access to the pair, and backup excludes contributor writes through the endpoint. Direct operator/native writes bypass these locks and must be paused for backup. The completed sidecar also records the deployment operator allowlist, so a restore can report recorded authority the destination host does not list. `restore-new` does **not** apply it: re-granting an operator is deployment-wide authority and stays an explicit decision (`--restore-operators`, or `operators add OPERATOR`), so a stale backup cannot silently reverse a revocation. See [Operator removal and restore policy](#operator-removal-and-restore-policy).

Copy a completed, quiescent backup pair off-machine using your normal encrypted backup system. Do not copy it during the next sync. Preserve the pair together with its `backups/PROJECT.http-operations.sqlite3` journal snapshot, so a restored project's acknowledged operations are not re-executed. Preserve file timestamps on the way out and on the way back (`cp -a`, `rsync -a`, or an archive that keeps mtimes): the complete sidecar's stat-only manifest keys on each file's `mtime_ns`, so a copy-back that resets timestamps makes `restore-new` warn that the native directory no longer matches its generation even though the bytes are intact. This is not an atomic transaction across arbitrary filesystem copies; take a filesystem snapshot or hold the project's `backups/PROJECT.lock` while copying (the `backup-copy` helper below does this for you). Legacy backups without a sidecar warn that outstanding requests/merge context require reconciliation.

Every run of `backup` also writes `runtime/backups/backup-status.json`: a schema-versioned, sorted-key record of the run with one entry per project, naming whether that project's pair (its `backups/PROJECT` native directory plus its `complete` `backups/PROJECT.coordination.json` sidecar) is complete, the UTC time it completed, and the reason when it is not. When the project has a separate rooms file, a complete entry also names `backups/PROJECT.rooms.json` and, when present, `backups/PROJECT.rooms.last-complete.json` with their SHA-256 in an optional `rooms` object, so an operator can see that the restorable generation carries rooms (kittrial-5bb.385 review s1). A complete entry also holds `coordination_sha256`, the SHA-256 of the sidecar this run made, and `copy_run_sha256`, that of the `backup-copy-run.json` that stands in `backups/`, if there is one. An entry that is not complete may hold `standing`: what the last complete entry of this project said of the pair that still stands, with its `completed_at`, `coordination_sha256`, `copy_run_sha256` where there was one, and `failed_parts`, each with its `part` and `reason` (an empty list says that no part failed; when it is not known, there is no `standing`). Each run takes it along from the record that it replaces, over any number of failed runs, as long as the sidecar that `restore-new` would use is the one named there; the next complete backup ends it. Only `restore-new` asks it: the project stays not complete for `--require-complete`, `--require-clean`, `health` and `backup-copy` (kittrial-qq4o). The per-project pair state is re-read from the files, so a run that fails or is skipped — and even a "successful" call whose sidecar is still `pending` — is recorded as **not** complete rather than assumed complete. A named or single-project run updates its own entries and carries the other projects' last known state forward instead of erasing it; `generated_at` and `scope` always describe that run, so a carried-forward entry is never presented as its result. Record scope is explicit: `"scope":"all"` means the run covered every project initialized at that moment, `"named"` means it covered only the projects listed. A named run refuses a name that is not an initialized project before it backs up or records anything (`backup NOSUCHPROJECT` leaves the record unchanged), and no run carries forward an entry for a name that is not an initialized project, so an entry an older kit recorded for a mistyped name is dropped by the next run.

Read that record on the host:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup-status
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup-status --require-complete
```

`--require-clean` is the stricter gate: everything `--require-complete` checks, and it also exits non-zero when any project is recorded `degraded` (complete, but missing something it should carry, today a guidance pair, or attachments that are damaged or lost), naming each. Use it before a release; keep `--require-complete` for the timer and the daily copy, which a degraded project must not fail. `backup-copy DEST --require-clean` refuses in the same case; without the option `backup-copy` copies a degraded project and names it.

`--require-complete` exits non-zero unless the last run used `--all` and every project initialized in the runtime is listed as complete with its pair still complete on disk, naming each project that is missing, not complete in the record, absent from the record (a project added after the last run), or no longer complete on disk. Use it as the gate in front of the off-machine copy, so a project that is absent from the schedule or whose pair is half written is noticed instead of being silently omitted.

#### What makes a run incomplete, and when it is too old

(kittrial-qq4o)

`backup` ends with one of three codes:

| Code | Meaning |
|---|---|
| 0 | Everything is in the backup. A project with damaged attachments is named, and is still 0. |
| 3 | The pair of every project and the web state are complete, but another part failed (task files, interviews). The last line names the project and the part. |
| 1 | The pair of a project, or the web state, is not complete. This wins over 3. |

- **A failed part.** When the task files or the interviews of a project cannot be backed up, the project's own `status` stays `complete`, because that is the state of its pair and the pair can be restored. The run's `status` is `incomplete`, `backup` ends with 3, and its last line names the project and the part: `backup incomplete for: alpha (task files) (see ...)`. `--require-complete` names them too, also from a record an older kit wrote, which called such a run complete. `backup-copy` still copies the project and names the part; `backup-copy --all-or-nothing` refuses.
- **Damaged or lost attachments** make the project `degraded`, not incomplete: the run stays `complete` and the copy off the machine goes on, because one file that is damaged for good would otherwise stop every copy from then on. The last lines of `backup`, `backup-status` and `health` name the project and how many files are missing from the backup (`alpha: 2 task files missing from the backup`), `restore-new` warns, and `--require-clean` refuses. Run `task-files verify PROJECT` then.
- **What is on disk.** `--require-complete` also looks at the files the record names with a size or a SHA-256 (the web state, the rooms, interviews and standards of each project): each must be a regular file, no link, and match. A `NAME.task-files` folder with no complete manifest is a backup that did not finish, and is named. A record of an older kit that names less is no fault.
- **What `backup-copy` leaves.** A web state that is degraded or not the recorded one, a `NAME.task-files` folder with no complete manifest, and a rooms, interviews or standards file that is not the recorded one are not copied. Everything else is, and the older copy of that part at the destination stays as it is. The run then ends as for a skipped project: `backup-copy skipped the web state: ...` or `backup-copy skipped the task files of alpha: ...` on stderr, `partial` in `backup-copy-run.json` with the part in its `left` list, no new completeness record, and a non-zero exit.
- **The web state.** Both halves (`http-state.json` and its records file) are made under temporary names first, and only then renamed. If either cannot be made, neither is replaced: the pair of the earlier run stays byte for byte, the entry is `degraded`, and its reason says from when that pair is. A state that is there but has no records file beside it is `degraded` too, at the usual place `http-state.json` as well as at a named one; so is a link to nothing or a folder in its place. Only when nothing at all lies there is the web state `absent`, which is no fault. `--require-complete` names a degraded web state and its reason.
- **A kill between the two renames** cannot be excluded. It leaves one new half beside one old one, and the record of the run before. The record holds the SHA-256 of both halves, and `--require-complete` compares them with the files, so it says which half is not the recorded one. Run `backup --all` then. A record of an older kit has no sums, which is no fault. At an off-machine destination, a partial `backup-copy` refreshes the web state but not the record, so the same check there names that difference.
- **The age.** `--require-complete` fails when the last run is more than 26 hours old, and when its time is more than 10 minutes in the future, each with its own sentence. The age counts from the start of the run (`generated_at`). `"backup_max_age_hours": N` in `deployment.private.json` changes the limit: a whole number from 1 to 8760. Any other value is refused with a sentence and is never read as "no limit". `--max-age-hours N` sets it for one call. Choose more than the time between two backups plus the length of one.
- **`health` says `backup=stale`** for a complete backup that is too old or from the future, and exits as for every backup that is not complete. After `backup=incomplete` and `backup=stale` it gives the first project or part and why (`reason=backup: ...`). The age is not part of what `backup-copy --all-or-nothing` checks: that judges what is there, not when it was made.

After going back to an older kit, a record with a failed part reads as invalid there until that kit's next backup.

The kit also ships a generic reference helper for the copy itself:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup-copy /srv/off-machine/beads-runtime
```

`backup-copy DEST` is per project (kittrial-5bb.160): it copies every project whose last complete pair is on disk now, and skips — naming it and why — every project whose pair is not complete (the last run did not record it complete, or its native directory, sidecar or journal is missing, pending, unreadable or changed). A skipped project's previous off-machine copy is left exactly as it was, never half-copied or emptied, and nothing already at the destination is removed or rewritten; the run exits non-zero when anything was skipped, so a partial run cannot read as a full success. `--all-or-nothing` keeps the older behaviour: exactly the `--require-complete` gate over every initialized project, refusing and copying nothing when any project is not complete. It then copies each project's last complete pair — the native backup directory as `DEST/PROJECT`, the complete sidecar as `DEST/PROJECT.coordination.json`, the separate rooms files as `DEST/PROJECT.rooms.json` and `DEST/PROJECT.rooms.last-complete.json` when the project has them (kittrial-5bb.385 review s1), and, when the project has one, its operation-journal snapshot as `DEST/PROJECT.http-operations.sqlite3` (the same shape a runtime's `backups/` directory has, so the copy can be copied back and restored) — and copies the run's completeness record only when nothing was skipped. Each project's `backups/PROJECT.lock` is held for that project's whole staging, while its coordination lock is held only long enough to re-check the pair and copy the small sidecar and journal snapshot; the long native copy runs after the coordination lock is released, so copying a large database does not block endpoint writes on it (both commands take the two locks in the same order, so no deadlock is possible). Files are staged in a per-run directory and then moved into place by rename rather than merged, so a concurrent `backup --all` cannot yield a mixed native directory beside a complete sidecar and stale destination files do not survive. Each project's native directory is also checked against the `mtime_ns`-keyed manifest its complete sidecar records, before and after that project's copy: a directory that no longer matches — a killed or interrupted run can leave it partly rewritten — is refused rather than copied, a directory that changes while it is being copied is refused, and a sidecar that records no manifest is reported as unverifiable instead of being called clean. The completeness record is replaced only when every project was copied: a failure, or a skipped project, exits non-zero with a clear error, removes the staging directory and leaves the completeness record already at the destination untouched, so the destination never gains a record that reads as a full success when it is not. It prints exactly what it copied, is credential-free and never touches a unit, timer or schedule. The scheduled, encrypted off-machine system, its encryption, retention and destination, remain the operator's: this helper is the reference the operator can gate and schedule, not a replacement for that system, and it cannot see whether a copy actually left the host.

**What the destination says after a partial copy (kittrial-5bb.160 review 2).** A partial run never removes or rewrites the completeness record already at the destination, which is that destination's only statement of when the LAST FULL copy was made and that the skipped projects' copies, left byte-identical, were complete then. It keeps `DEST/backup-status.json` exactly where it is, byte for byte, and publishes beside it `DEST/backup-copy-run.json`: a schema-1 record of that one run with its UTC `generated_at`, whether it ran `--all-or-nothing`, `copied` (each project with its `generation`: the completion time the last run recorded, the SHA-256 of the complete coordination sidecar copied, the native directory's recorded manifest digest when the sidecar carries one, and—when the project has rooms—the SHA-256 of the `.rooms.json` and its last-complete copy; and, when the task files or the interviews failed in the backup that was copied, `failed_parts` with each `part` and `reason`), `failed_parts_recorded` (always true: an entry without `failed_parts` had no failed part, which the record of an older kit does not tell), `kept` (the entries of earlier runs, in the form of `copied`, for each project that this run did not copy and whose copy still stands here: taken along from the record that this one replaces, over any number of runs, as long as the coordination sidecar here is the one the entry names; left out when there is none), `skipped` (each project with the reason), and `full_record` — the completeness record the skipped projects' copies belong to, named with its own `generated_at`, `scope` and `status` and the SHA-256 of its bytes. Its `note` says in words that the skipped projects' copies that `kept` does not name are those of that full record, or, when the destination held none, that a skipped copy cannot be attributed to one and was not touched. Every run writes the run record, so a later full copy replaces a previous partial one, and of an earlier run only `kept` is left. From the destination alone, with no log and no runtime, a reader can tell which project copy came from which run. These two files are statements for a reader; nothing in the kit validates them at the destination. `restore-new` validates them when they are in the `backups/` it restores from.

**Which record each command reads.** `backup-status` reads the runtime's own `backups/backup-status.json`, never the destination, and `backup-copy` writes nothing to it: after a partial copy `backup-status` still reports exactly what the last `backup` run recorded — the skipped project not complete with its reason, and the same degraded count — and `--require-complete` still exits non-zero until a fresh successful `backup` covers it. `restore-new` reads the project's complete coordination sidecar `backups/PROJECT.coordination.json`, falling back to the durable `backups/PROJECT.coordination.last-complete.json`; no record decides what is restored. It asks a record only for what it says: the time of the backup, and whether the task files or the interviews failed (exit code 4). It asks `backups/backup-copy-run.json` first. The entry of the project there, in `copied` or in `kept`, counts only when its `coordination_sha256` is that of the sidecar that is restored, and only in a record that says whether a part failed. Then it decides, with or without a failed part. One thing goes before it: a backup that this runtime itself made after the copy was put back. `backup` writes two SHA-256 into the project's complete entry in `backup-status.json`: `coordination_sha256`, that of the sidecar it made, and `copy_run_sha256`, that of the `backup-copy-run.json` that stands in `backups/` at that moment (left out when there is none, or when it cannot be read). That entry decides instead when it names the sidecar that is restored and the copy record that stands there now. No times are compared, so the clocks of the two machines do not matter. This holds for each project by itself. `backup` does not change `backup-copy-run.json`. When no entry of the copy record counts (another pair is there, or the record is missing, a link, unreadable, invalid or from an older kit), `backup-status.json` decides. A bad copy record never stops a restore, nor the next copy, which then keeps nothing from it. So after a partial copy, each project is judged by the run that copied it. When the last run could not back up the project's pair, its entry in `backup-status.json` is not complete, and its `standing` is asked in its place, by the same rule, but only for the sidecar that it names: so a failed night does not hide that a part of the pair that still stands had failed. The note about damaged attachments always comes from `backup-status.json`. If an operator points a runtime root at the destination itself (a copy-back used as a runtime), `backup-status` there reads that destination's `backup-status.json` — the last full copy — and does not read `backup-copy-run.json`, so the partial run's skips are visible only in the run record beside it. One case is not seen: somebody puts the very same copy back a second time, and does not put back its `backup-status.json`. The copy record is then the same as before, so an own backup of the same sidecar made in between still decides.

**A nightly backup and a copy off the machine: one unit (kittrial-qq4o).** Do not write `backup --all` and `backup-copy` as two `ExecStart=` lines of one service: systemd does not run the second line when the first one fails, so one failed attachment would end the service before the copy. A `-` before the first line would run the copy and hide the failure. Write the copy as `ExecStopPost=` of `beads-backup.service`, which systemd runs after the backup whatever its result, and let it look at the exit code:

```ini
[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 /home/beads/orchestra/admin.py --root /home/beads/beads-runtime backup --all
ExecStopPost=/bin/sh -c 'case "$$EXIT_STATUS" in 0|1|3) exec /usr/bin/python3 /home/beads/orchestra/admin.py --root /home/beads/beads-runtime backup-copy /srv/off-machine/beads-runtime ;; esac'
TimeoutStopSec=infinity
```

The copy runs after 0, 1 and 3, so that one bad project does not cost the others their copy. It does not run when the backup was stopped by a signal (`EXIT_STATUS` is then the name of the signal) or gave no exit code. The unit ends with the code of the backup: after 1 or 3 it is failed with `status=1` or `status=3`, although the copy ran, and the lines of the copy in its journal name what was skipped. When the backup ended with 0 and the copy failed, the unit is failed too. `TimeoutStopSec=infinity` is needed: without it systemd ends the copy after its default stop time, usually 90 seconds. The template and its timer stay as they are; add the last two lines to your copy of the service.

**After exit code 1.** While one project or the web state is bad, `backup --all` exits 1, and this unit still copies what is good. `backup-copy` copies every healthy project and skips the bad one, or a degraded web state. It leaves the previous off-machine copy of what it skipped and the destination's completeness record untouched, names it, records the partial run beside that record and exits non-zero (kittrial-5bb.160). The off-machine copy of the bad project gets older every night, so repair the cause soon. Fix the bad project (or retire it) and the next full run publishes a new completeness record, replacing the partial run record with a complete one. If `backup` exits 1 before it backs anything up, the unit copies the last complete backups again.


If restore is interrupted, the new destination may exist with only part of the restore completed. When the native step of `restore-new` fails, reaches its ceiling or is stopped (`SIGTERM`/Ctrl-C), the kit stops the restore client's process group, prints `restore-new did not complete: ...` naming the cause and the partial project, and exits non-zero without the re-point, the coordination sidecar, the journals or the operation journal: the destination then exists with an initialized but partial database (its `.beads/metadata.json` still holds its own fresh identity, so bd may refuse it). A `kill -9` of `admin.py` itself runs no cleanup, so the client may still be writing the destination's database for a while. Preserve it for inspection; retry recovery into another unused destination. Do not delete the source or force reuse of the partially restored target. While a destination left by a stopped or timed-out restore remains in the runtime, a `backup` of it fails (`backup 'default' not found`), so expect `backup --all`, `backup-status --require-complete` and `backup-copy` to report the runtime incomplete until it is dealt with; the source project's own backup pair is not touched. Retire such a project with `retire-project` ([Retiring a project](#retiring-a-project)); recovery drills are still better run in a separate runtime than in a live one. When the native step fails on a damaged backup or a refused password instead, the destination is an empty, working project rather than a partial one, and the notice says so; retiring it needs no flag. When the restore stops before `add-project` initialized the destination, the notice says the directory exists but is not a working project. A `SIGTERM` during the identity step that follows the native restore is reported like a stop during the restore itself. Every way the restore can stop after the destination starts to exist prints the notice, naming the step: a failure, `SIGTERM` or Ctrl-C in the `add-project` step, in the native restore, or in the re-point and coordination step. If the destination's directory has disappeared by then, the notice says that instead. Ctrl-C ends with exit status 130, and a refusal ends with one line (`ValueError: ...`), not a traceback. Only the kit's own refusals are shortened: any other error keeps its traceback. A `deployment.private.json` or `--file` payload that is not valid JSON is a refusal that names the file. Verify pending reservations, comments, lifecycle events, baselines and slot context before switching clients.

### The cost of many projects on one server

With pinned bd 1.2.2 and Dolt 2.2.0, catalog checks on writes get slower as the
server holds more project databases. The [measured investigation](../reports/BD_DATABASE_SCALING.md)
includes actual bd SQL, repeated synthetic timings, fixture limits and raw samples.
At 1, 20 and 50 databases the native create medians were 0.338, 0.909 and 2.126 s;
native list/show stayed near 0.2 s for the measured issue history. These values are
not guarantees for other schemas, concurrent loads or arbitrary read histories.

- **Captured cause.** Each measured native write and merge-slot command issued two
  filtered `INFORMATION_SCHEMA.COLUMNS` checks. Pinned add-project samples issued
  73 such checks, in addition to other SQL. The count is captured, not inferred.
  The predicates name the selected schema, but pinned Dolt still builds the catalog
  across databases. See the report for elapsed query times and exact sources.
- **Keep the current pin.** Beads 1.3.1 replaces two cursor-column probes but
  adds TABLES probes and expands migrated schemas. The available evidence does
  not show a cost reduction; add-project was about 1.6 times slower. The kit also
  fails compatibility checks with 1.3.1. Migration prevents 1.2.2 from using that
  database, reads included, and has no data downgrade. See the report for the
  measurements, independent review findings and upgrade requirements.
- **Names and the limit.** `admin.py project-creations --usage` and the operator
  setup-status view report `project_databases` used/limit. The default limit is 20;
  a listed operator can record another value with
  `admin.py project-creations --set-server-limit N --actor OPERATOR`.
  The count comes from names under `projects/`, retired directories and creations
  holding names, including damaged records. It is not a server-catalog query;
  an unrepresented database can be missed, while a reservation may precede one.
- **Enforcement.** The cap stops web creation only. Operator `add-project` remains
  permitted above it.
  Archived/retired records do not remove the database or its catalog cost. The kit
  never drops a database. Twelve visible projects can therefore exhaust 20 names.
- **Creation time.** Pinned add-project took about 7 s with one existing database,
  23 to 26 s at 20 and 62 s at 50 in the synthetic measurements. One creation
  runs at a time on a server, so at 20 to 50 databases it can keep every other
  creation refused as busy for about 25 to 60 seconds, longer as the server fills.
  Web creation can take up to the service's `--create-timeout` (900 seconds).
- **Planning.** Retain 20 for these pins: measured create at 20 is about 2.7 times
  the one-database cost. Compare the filesystem count with an operator-authorized
  catalog count and passive operation timings; count errors are not zero usage.
- **Release and backup.** The report's 25-target synthetic releases and backups at
  50/100 databases are single observations, not a repeated curve or deployment
  guarantee. Backup sends no catalog checks; its growth follows project count.

### Retiring a project

`admin.py retire-project PROJECT --actor OPERATOR --reason TEXT` takes a project out of the runtime without deleting anything. It is for a project a stopped `restore-new` left behind, or a drill project you no longer want backed up. It is also how an operator removes a project creation that `add-project` or the web interface started and that stopped half way (with `--force` when the half-made project cannot be read): the creation record is then marked removed, the creator's place is free again, and the name stays retired.

What it does:
- It moves `projects/PROJECT` to `retired/PROJECT-<UTC stamp>` with one rename, under the project's backup lock and coordination lock.
- The project is then not initialized. `backup --all`, `backup-status --require-complete` and `backup-copy` stop counting it, and the endpoint answers "Unknown/uninitialized project" for it.
- `backups/PROJECT`, every other project's backups and the Dolt database are not touched. To undo, move the directory back.
- Both steps are written to `retired/journal.jsonl`: the intent before the move and the result after it, each with the actor, the reason, what the checks found and whether `--force` was used.
- **What holds a retired name is the directory, not the journal.** A name is refused for a new project (`add-project`, `restore-new`, a creation from the web interface) because `retired/NAME-<UTC stamp>` exists; that list of directories is the only thing read. `retired/journal.jsonl` is an audit trail for people: the kit appends to it and never reads it, so a broken or missing journal unprotects no name and stops nothing. Do not rename or remove a `retired/NAME-<UTC stamp>` directory: its database is still on the server, and without the directory the name could be used again and would adopt it.

`--force` is needed when the project looks like a working tracker, holds the merge slot, or has pending reservations. The checks fail closed: what cannot be read is treated as the dangerous answer. The refusal names what it found:
- **It looks like a working tracker:** bd reads the project and it holds issues, or metadata is absent while the same-named server database holds issues. The state of its backups does not matter; a healthy project whose last backup failed is still a healthy project.
- **Nothing could be checked:** the Dolt server (or bd itself) could not be reached, the server did not answer the probe within 15 seconds (a frozen server does not make the command hang with its locks held), or the database-list response was malformed or ambiguous. If a same-named database exists but its issue count cannot be read, that is also treated as unknown. The project may be a healthy tracker, so this needs `--force` too. Start the server and retry instead when you can.
- **Its `.beads/metadata.json` is there but unusable:** it cannot be opened, is not JSON, or does not record the Dolt server coordinates together with `"dolt_mode": "server"`. The kit cannot tell what the project is, so this needs `--force`. bd is never run on such a project: without the server coordinates and that mode bd would fall back to an embedded database, create `.beads/embeddeddolt` inside the project and report it as empty.
- **The merge slot** is held, or bd reads the project but could not read its slot.
- **Reservations:** pending receipts in its request journals, or receipts that could not be read.

A project a stopped restore left behind needs no flag: the server answers and bd rejects the project. An empty project that bd reads (what a restore that failed before writing leaves) needs no flag either. A directory that was never initialized (no `.beads/metadata.json`: what a stop during the `add-project` step leaves) needs no flag only when the Dolt server can answer and no same-named server database exists or that database contains no issues. If the server cannot be reached, the check fails closed and retirement needs `--force` (or retry after starting the server).

For a partial or uninitialized destination, `restore-new` prints the plain
`admin.py retire-project PROJECT --actor OPERATOR --reason TEXT` command first.
If it is refused because the half-restored DB has issues or the server is
unreachable, read its output and repeat it with `--force`.

"bd rejects the project" is any refusal by bd while the server answers. By design that also covers a project whose recorded `project_id` or `dolt_database` was changed by hand so that it no longer matches its database: bd refuses it exactly as it refuses a partial restore, the kit cannot tell the two apart, and it retires with no flag. Nothing is deleted, and moving the directory back undoes it.

`retire-project` is refused, with or without `--force`, while a `restore-new` into that name is running: the restore holds `backups/PROJECT.restore.lock` for its whole run. Wait for it to finish or stop it first.

If the move itself fails (for example `retired/` is on another filesystem), nothing is changed, the journal gets a `failed` line after the `intent` line, and the message says so. `retired/` must be a real directory: while it is a symlink, `retire-project`, `add-project` and `restore-new` all refuse, because retired names could not be checked.

Afterwards:
- **The name stays reserved.** `add-project PROJECT` and `restore-new SOURCE PROJECT` refuse a retired name and print the retired entry, because the database of that name is still on the server and a new project would adopt it.
- **The gate passes at once.** `backup-status --require-complete` ignores the entry the last run recorded for the retired project. The record's own `status` stays `incomplete` until the next `backup --all`, which drops the retired entry; a health line built on that status recovers then.
- **Retired names are visible.** `backup-status` prints them in a `retired` list (the key appears only when there are any), and `backup-copy` prints them and does not copy them.
- **The web interface.** The command cannot see the web service's state. If the project is registered there, archive it in the web interface first; otherwise its task pages answer the endpoint's "Unknown/uninitialized project". The command prints this reminder every time.
- **Deleting for good** (dropping the database and the retired directory) has no command yet.

**Upgrade note: reconcile commands and an empty allowlist.** `requirement-reconcile`, `reference-reconcile`, `capability-reconcile`, `record-reconcile` and `reconcile-request` now refuse an actor that is not on the deployment operator allowlist. A deployment that has never configured operators must add the acting operator first, or every one of these commands refuses with "No operator allowlist is configured":

```bash
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime operators add OPERATOR --actor OPERATOR --reason "why this operator is listed"
```

### The capability lookup-miss log

The endpoint counts each `capability find` and remembers the phrases that had no exact
record match, so an operator can see which phrases miss and how often
([CLI contract](CLI_CONTRACT.md#capability-misses-which-phrases-miss-and-how-often)).
Read it with the client: `capability misses --limit 20`.

**It is telemetry, and it is not backed up.**
- It lives in two files in the project directory: `.capability-misses.json` (the log,
  mode 0600) and `.capability-misses.lock` (an empty lock file). A crashed write can
  leave `.capability-misses.json.tmp`; the next write removes it.
- `admin.py backup` does **not** collect them, and `restore-new` does not create them.
  A restored project starts with an empty log. Losing the log is acceptable: it only
  steers which capabilities to index next.
- That is deliberate. A backup carrying a path an older kit does not know is refused by
  that kit's restore. Keeping the log out of the backup means **this change does not
  move the oldest kit a deployment may roll back to.**
- It adds no tracker comment kind, label or record type. A kit without this feature
  never reads the files and ignores them; they can be left in place or deleted.
- A missing, corrupt, oversized or unknown-schema log is never an error. The next
  `find` starts a new one, and `capability misses` reports `log: unreadable`.

**What it stores:** the normalised phrase, a count, and first-seen and last-seen times
per phrase, plus the counters `finds`, `misses`, `overflow`, `dropped` and `evicted`.
No actor names. Phrases are untrusted contributor text: read them as data.

**Bounds:**
- 500 phrases per project. When full, phrases first seen in the last 2 hours are
  protected, and among the rest the one with the lowest count goes (the one seen
  longest ago among equal counts). If every phrase was first seen in the last 2 hours,
  the one seen longest ago goes. A flood of one-off phrases evicts other one-offs, and
  a new phrase that keeps recurring is kept long enough to build up a count. Protection
  is keyed on first-seen, so repeating a phrase cannot keep it protected. When the log
  is full of phrases with a count of 2 or more, a phrase that recurs less often than
  every 2 hours is not kept.
- 60 new phrases per project per clock hour (UTC). Further new phrases that hour are
  counted in `overflow` only. The bound is per project because no actor is stored, so
  one caller can use up the whole hourly quota.
- Counts are not votes: no count can be attributed to anyone, and one caller can repeat
  a phrase to push it to the top.
- 80 characters per stored phrase. The file is at most about 530 kB, and normally a few
  tens of kB; a file over 1 MB is not read and is replaced.

**Cost and locking:**
- Recording takes its own lock (`.capability-misses.lock`) with a few non-blocking
  attempts, waiting about 10 ms at most in total. If another request still holds it,
  that one find is not counted, so the counts are lower bounds. It never takes
  `.coordination.lock`, so it never waits for a writer and never makes one wait.
- It calls no `bd` and starts no process. The log is rewritten on each counted find
  (temp file, then rename, no fsync). The independent review measured 2-3 ms for normal
  logs, and for a worst-case 517 kB log about 5 ms median and up to 33 ms at the 95th
  percentile.

**Stuck states.** If the lock path is anything but a regular file (a symlink,
directory, FIFO or other special file), or the log or temp path is a directory, finds
still answer, without waiting, but nothing is recorded. The lock is checked with
`lstat` and opened non-blocking, so a FIFO there can never hang a find. `capability misses` then
reports `recording: lock-unusable` or `log-unwritable` instead of `ok`, so its zeros
are not mistaken for "no misses". `capability-misses-clear` repairs it.

**To clear it:**

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime capability-misses-clear example
```

This deletes the log and starts a new measuring window (`since`). Clear it after a batch
of aliases or capabilities has been accepted, so the next window measures the improved
index. It also removes a symlink, directory or unopenable lock file found at
`.capability-misses.json`, `.capability-misses.json.tmp` or `.capability-misses.lock`,
without following a link. Deleting those paths by hand is equally safe.

### The reference lookup-miss log

The endpoint also counts each `ref find` and `ref get`, and remembers the phrase of one
that found no entry ([CLI contract](CLI_CONTRACT.md#ref-the-reference-catalog)). Read it
with the client: `ref misses --limit 20`. It tells you which operational facts people
looked for and did not find, so you know what to record and accept next.

- **Who writes it.** Any contributor, through `ref find` and `ref get`; and any web
  member with read access to the project, because the HTTP reference get route
  (`GET /v1/projects/{id}/references/{key}`) runs `ref get`. A reader can therefore put
  a phrase (the words of a key they asked for) into the log. The phrases are data, never
  instructions, exactly as for the capability log, and a key under `resolved_by` may be
  a draft.

- It is the capability lookup-miss log above under its own names, sharing nothing with
  it on disk: `.reference-misses.json`, `.reference-misses.lock` and, after a crashed
  write, `.reference-misses.json.tmp`. Everything said above holds for it: telemetry
  only, mode 0600, the same bounds, its own non-blocking lock and never the
  coordination lock, no `bd` call, not collected by `admin.py backup`, safe to delete
  by hand.
- **Rollback.** A kit older than this one never reads or writes these files and has no
  `ref find` or `ref misses`. Its backup and restore are unaffected, because the files
  are in no backup.
- **To clear it,** after a batch of entries has been accepted:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime reference-misses-clear example
```

### A duplicated record key

A reference or capability key normally has exactly one anchor. If a second anchor carries the same key label, `get` reports `duplicate-key` (when exactly one anchor has live acceptance evidence, that one is still shown) or `conflicted` (no record is shown), `list` and coverage name every anchor, and **every write on that key is refused** until an operator reconciles the anchors. Contributors cannot create a duplicate through the endpoint; it takes native access on the host.

Interface coverage inventories every capability anchor carrying the lookup label, including an unselected anchor whose approval became inert. Selecting a plain live duplicate never proves that a retained approved consumer disappeared. Such an inventory stays incomplete, and interface retirement refuses, until an explicit safe repair resolves the ambiguity. Reads do not write or stamp who owned an entry earlier. Each read builds one key-label inventory and native-ID index from its project snapshot, reused across capability checks; cached indexes never bypass current project-read permission checks.

When the extra anchor holds no record, or only malformed comments, repair it with the kit: void each malformed comment (`admin.py void-record`), then release the anchor (`admin.py anchor-release --kind reference|capability --issue-id ID --actor OPERATOR --reason TEXT`); the key leaves the duplicated state and writes work again.

When the extra anchor holds a well-formed record, a void cannot repair it: a void never withdraws a well-formed record the entry reads, and that includes acceptance evidence. Release the wrong anchor by name instead. First read every anchor (`capability get KEY` or `ref get KEY` names them, and `history` shows each one) and decide which is the genuine one. Then, on the host:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime anchor-release PROJECT --kind capability --issue-id PROJECT-FORGED --actor OPERATOR --reason 'forged beside PROJECT-GENUINE' --duplicate
```

`--duplicate` releases the NAMED anchor only. Every refusal comes before the first write:

- The actor is not on the deployment operator allowlist (checked before any read).
- The row is not an anchor of that kind, was already released, or carries more than one key label.
- The key is not duplicated. The anchors are counted exactly as every write counts them, so the last anchor of a key is never released this way.
- The named anchor holds a record this kit cannot read (a newer record version).
- The named anchor holds a readable record and no remaining anchor does. "Readable" is what a reader would present: an anchor that is record-less, whose records are all voided, or that reads `malformed`, `unsupported` or incomplete does not count, even when its revisions themselves parse (one other bad comment on an anchor makes readers refuse the whole entry). An accepted, superseded or drifted entry counts. A `draft-only` entry counts when it shows a proposed revision, or when its acceptance is inert because its operator was removed (`acceptance-inert`); it does not count when its record says accepted and there is no acceptance evidence at all (`accepted-without-evidence`), because it then shows nothing to revise from. A key is never left with nothing readable: deal with the other anchor first (release it; void its malformed records first if the plain mode asks for that), which leaves the readable one as the key's only anchor.
- The named anchor carries acceptance evidence that no void names, **live or inert**. It needs the extra flag `--set-aside-evidence`. That covers the anchor readers currently select: among duplicates only live acceptance evidence selects an anchor. Inert evidence (its operator was removed from the allowlist) counts, because it would read live again if that operator were re-added.
- The named anchor reads `malformed` and carries live acceptance evidence. It may be the key's accepted record behind one bad comment: void that comment first (`admin.py void-record`), then run the release again.
- The named anchor reads an accepted record and no remaining anchor reads one. The key never loses its only accepted record; release the other anchor instead. Live acceptance evidence on a remaining anchor is not enough: an operator accept that stopped after writing its evidence and before the accepted revision leaves evidence on a draft.
- A capability anchor retains an approved interface declaration that no remaining anchor retains with matching F3 evidence. `--set-aside-evidence` does not override this check. Historical, inert and voided approvals on the released anchor still require preservation. A remaining anchor preserves a declaration only when its newest approved revision still carries it and is the accepted revision read now; a withdrawn historical copy, draft or inert newer approval does not. An honoured capability retirement has already withdrawn its declarations and permits release without claiming preservation; an inert retirement does not. The pinned interface project, key, revision and role must match (local and explicit tokens for the same project are equivalent). This prevents duplicate repair from silently discarding a consumer declaration.

For that declaration-preservation refusal, normally release the **plain/non-declaring duplicate** instead, retaining the declaring anchor. With the key unique again, an authorized coordinator/operator can explicitly revise and accept an empty declaration when withdrawal is intended; until that approval, the consumer still blocks interface retirement. A genuine duplicate that retains the same approved declarations can still be released, including an inert duplicate beside a live approved copy. Its audit reports only the declarations actually preserved by current matching copies. Releasing an honoured retired anchor instead records that its declarations were already withdrawn.

If another refusal also prevents the alternative release (for example it would leave only an inert accepted record), leave coverage incomplete and reconcile the authority and intended record with the project owner/operator. Restore an issuer's standing only when that is independently appropriate, not merely to bypass a guard. Do not strip a declaring anchor's labels or void its history as a shortcut: that would erase the declaration from the inventory. Conflicting declarations may need an explicitly reviewed consolidation; this command does not invent or approve that content.

What a release does, in order: it settles the pending receipt the row's `request:` label names, closes the row if it is open, adds one audit comment as the operator, then removes the state, `request:` and `request-content:` labels and, last, the key label. The type label and every comment stay, so nothing is deleted and the row stays hidden from `work`. Each step is skipped when already done, so a re-run after an uncertain write finishes the release.

The audit comment names the operator, the reason, the key, the anchors that remain, which anchor readers selected before and select now, every record set aside (revision and hash), every piece of acceptance evidence set aside (revision, record hash, operator, decision id, live or inert), and the count of other records on the anchor (capability aliases and verifications) that stop counting for the key. The printed JSON carries the same facts: `remaining`, `selected_before`, `selected_after`, `records`, `evidence_set_aside`, `stop_counting`.

A released row is no longer an anchor of any key and is never read for one again. **Evidence set aside stays set aside**: re-adding the operator who recorded it does not bring it back, and the key reads exactly as it did after the release. The release cannot be undone through the kit. Aliases and verifications on the released anchor stop counting; record them again on the remaining anchor if they are still wanted. Take a backup afterwards.

Which anchor to name, by shape:

| The key's anchors | The safe sequence |
| --- | --- |
| a genuine draft and a record-less anchor (orphan) | plain `anchor-release` of the orphan |
| a genuine draft and a forged draft | `--duplicate` on the forged one |
| two accepted anchors, both with live evidence | `--duplicate --set-aside-evidence` on the forged one |
| an accepted anchor and a draft whose accept stopped after its evidence | `--duplicate --set-aside-evidence` on that draft |
| a forged accepted anchor whose evidence is inert (or by an unlisted author) and a genuine draft | `--duplicate --set-aside-evidence` on the forged one |
| a genuine entry whose acceptance is inert (its operator was removed) and a forged draft | `--duplicate` on the forged draft; the genuine entry keeps its evidence and reads accepted again if the operator is re-added |
| two anchors whose acceptance is inert | `--duplicate --set-aside-evidence` on the forged one: its inert evidence is set aside for good. If you cannot tell which is genuine from the records, re-add the operator(s) first so the entries read as they were accepted, decide, then release with the same command; or use the host procedure below |
| a genuine draft and a forged anchor whose record says accepted but carries no acceptance evidence (it reads `draft-only` with `accepted-without-evidence`) | `--duplicate` on the forged one; no flag is needed, it has no evidence. The genuine draft is not released beside it: the forged anchor shows nothing a contributor could revise from |
| an anchor that reads `malformed` beside a readable one | void the malformed comment, or `--duplicate` on the malformed anchor when it is the forged one and carries no live evidence |

Three shapes have no clean kit path:

- **A forged accepted anchor with LIVE evidence beside a genuine draft.** The forged anchor holds the key's only accepted record, so it is not released. Release the genuine draft with `--duplicate` (the forged anchor is readable, so this is allowed), then revise and accept the right content on top of the anchor that remains.
- **A forged anchor that holds a record version this kit does not read (`reference-entry-v4`, `capability-entry-v2`), a `reference-entry-v3` record with an authority type this kit does not know, or an unknown record kind of the family.** This kit cannot judge it, so it refuses to release it, and it refuses to release the genuine anchor beside it (nothing readable would remain). Use the host procedure below, or a kit that reads the record. A `reference-entry-v2` record, or a v3 record with a `decision` authority, is one this kit reads: a forged anchor holding one is judged like any other and can be released with `--duplicate`. A kit older than that authority type cannot judge it.
- **Two anchors that both say accepted and carry no acceptance evidence.** Neither can be genuine: the kit writes the evidence before an accepted revision, so there is no entry to protect and nothing a contributor could revise from. `--duplicate` is refused on both (no remaining anchor holds a readable record), and the refusal's advice does not apply. Use the host procedure below on both anchors, then propose the entry again.

When two anchors both have live acceptance evidence, the key reads `conflicted` and neither is selected. Decide which is wrong, with the project owner if it is not obvious, and release that one with `--duplicate --set-aside-evidence` only when the preservation checks above pass; the other becomes the selected anchor, and the output shows it. Do not try to void the acceptance evidence first: that void is refused.

On an older kit (rollback), a released anchor that still holds records is not read for its key either, but that kit lists it as a `malformed` entry with no key in `coverage` until the kit is rolled forward. A project backup taken with duplicates restores them as they were, and the release works on the restored project.

Last resort for the other malformed/unsupported shapes above, after deciding the case by other means: on the host, as an operator, remove the type, key and state labels from the wrong anchor with the native tool under the kit environment, for example for a capability. This is **not** a bypass for the retained-interface-declaration refusal:

```sh
bd update PROJECT-FORGED --remove-label capability --remove-label capability-key:KEY-SLUG --remove-label capability:accepted
```

Use the labels the forged anchor actually carries (`bd show PROJECT-FORGED --json`). The stripped issue stays in the database, closed, with its comments, as evidence; it no longer counts as an anchor, and writes on the key work again. Record what you did and why on the genuine anchor's project, and take a backup afterwards.

### Deeply nested JSON

**Known limits of this section (coordinator note at integration, from the independent
review of kittrial-5bb.108; tracked as kittrial-5bb.111).** The guard covers record
comments and caller requests. It does not yet cover three host-written inputs: issue
metadata set with the native tool (`bd update --metadata`), the project's `.sessions.json`,
and the `--file` payloads of `admin.py` commands. JSON nested thousands of levels deep in
the first two still makes `work` and `brief` fail for the project, on this kit as on older
ones. The list below of what fails on an older kit is also incomplete: proposal, proposal
disposition, contribution-settings and requirement-revision comments, and a lifecycle
record stored as a state reason (which the listing command does not print, because it reads
only comments), fail reads there too.

Resetting issue metadata with `bd update ISSUE --metadata "{}"` merges into existing metadata (a no-op); clearing it requires `bd update ISSUE --unset-metadata KEY`, which removes the key and both kits recover.

The kit refuses JSON nested more than 64 levels deep wherever it parses text that
somebody else wrote: a record comment, a `--file` attachment, a payload argument, a
request to the endpoint, an HTTP request body, a cursor. The deepest JSON the kit itself
writes nests 4 levels.

- **A record comment** nested deeper (which only a host write can produce: the record
  prefixes are refused for contributors) reads as a malformed record of its kind. It
  fails only its own entry or task: `work`, `brief`, `ref`, `capability` and `proposal`
  reads carry on for everyone, the entry is named in `coverage`, and `void-record`
  repairs a reference or capability record as it does any malformed one. Before this,
  one such comment made the reads exit with `RecursionError`, made `work` exit 124 for
  every actor of the project, and made `void-record` fail the same way.
- **A void does not repair the project for an older kit.** The voided comment stays in
  the tracker, and a kit before this one parses a record comment before it applies a
  void, so it fails on that project exactly as it did before the void. Measured on the
  kit before this one, one comment at a time: an over-deep reference or capability
  record fails that catalog's reads and `work` for every actor; an over-deep review,
  integration-revert or record-void comment fails `work` for every actor and the
  task's `brief` and `review`; an over-deep checkpoint fails only that task's `brief`;
  the other record kinds did not fail a read. A project with no such comment reads
  identically on both kits.
- **Before rolling such a project back to an older kit, remove the comments.** The
  native tool has no command that deletes a comment, so this is a direct delete in the
  tracker database, on the host, as an operator, under the kit environment, in the
  project's directory. Take a backup first (`admin.py backup PROJECT`); the backup is
  the only copy of what you remove. List the over-deep record comments with the kit's
  own scan (comment id, then task id):

  ```sh
  bd sql "SELECT id, issue_id, text FROM comments WHERE text LIKE 'Kind: %'" --json \
    | python3 -c "import json,sys; sys.path.insert(0,sys.argv[1]); import record_json as r; [print(c['id'], c['issue_id']) for c in json.loads(sys.stdin.read()) if r.nesting(c['text'].partition(chr(10))[2]) > r.NESTING_MAX]" /home/beads/beads-team-kit
  ```

  Remove each one, then run the listing again; it must print nothing:

  ```sh
  bd sql "DELETE FROM comments WHERE id = 'COMMENT-ID'"
  ```

  Both kits then read the project (checked on a runtime for every record kind, with
  `work`, `brief`, `review`, `history`, the catalog lists and a backup afterwards). A
  void record that named a removed comment stays and is harmless. Record what you
  removed and why on the project, and take a backup afterwards. On this kit and later
  ones the delete is not needed: `void-record` is the repair.
- **A request** nested deeper is refused with `JSON nested too deeply (more than 64
  levels)`: exit 2 over SSH, and HTTP 422 `Request body is not valid JSON` from the web
  service. Nothing is written and no operation is reserved. Before this, some routes
  answered exit 124 "outcome unknown" although nothing had been written, and the web
  service answered HTTP 500.
- **Why a fixed bound.** The interpreter's own limit is about a thousand levels and
  depends on the Python version and on how deep the call stack already is, so the same
  text could parse in a writer and fail in a reader. The bound is checked by counting
  brackets in one pass before any parse, so it gives the same answer everywhere and costs
  time in proportion to the text, however malformed the text is (about half a second for
  the largest request the endpoint takes, 2 MB).

### Malformed structured history

A comment that claims a reserved machine format (`Kind: contribution-review-v1`, `Kind: task-checkpoint-v1`) but fails validation makes `brief`, `review` and `refresh` fail for that task. Repair it on the host; never edit or delete rows in the native database.

Read the incident first: `brief PROJECT-TASK` fails naming the offending comment id, and `history PROJECT-TASK` returns its exact bytes. Configure the operator allowlist once per deployment, then build a void payload and submit it with the host command:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime operators add OPERATOR --actor OPERATOR --reason "why this operator is listed"
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime operators list
```

```json
{"schema_version":1,"operation":"void-record","operation_id":"void-1","task":"PROJECT-TASK",
 "target":"COMMENT-ID","target_kind":"contribution-review","target_sha256":"SHA256-OF-ORIGINAL",
 "original":"EXACT ORIGINAL COMMENT TEXT","reason":"WHY THIS RECORD IS VOID","disposition":"void"}
```

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime void-record PROJECT --actor OPERATOR --file void.json
```

`target_sha256` is the SHA-256 of `original` encoded as UTF-8, so the record proves which bytes were reconciled. Operator authority is server-side configuration, never the payload's own `operator` string: the deployment allowlist (`operators` in `deployment.private.json`) is the single authority source, the endpoint supplies it to every read and to `refresh`/`render`, and reads require the void's stored native author to be on it as well as to match the name in the payload. `ORCHESTRA_OPERATORS` is not an authority source; a host command refuses when it is set to a set that differs from the deployment configuration, instead of authorizing a write the endpoint would ignore. `void-record` refuses any actor outside the allowlist; a deployment that configures no operators authorizes nobody. A contributor therefore cannot make a void valid by naming their own actor as the operator, so a forged or self-authored void is inert even if the generic raw-write guard is bypassed. Void records are append-only and are written only by this host command; the record-void prefix is reserved, so any raw `comments add` write of one is refused on the contributor endpoint, exactly like a raw review or handoff record. The guard parses the `comments` request structurally: it resolves `add` past leading flags, refuses an attachment transported before `add`, and refuses the operator-only `-a`/`--author` spelling, so the reviewer's `["comments","@attachment:a","add",TASK,"-a","ops-james"]` forged-authorship request fails closed with zero native writes. A malformed, stale, foreign-authored or unconfigured-author void comment is ignored and reported rather than applied. Nothing is deleted: the original comment, the void record and its actor, timestamp and reason all stay in native history, in `history` reads and in rendered pages, and native backup plus `restore-new` preserve both. Reads expose applied voids in `review.recoveries`. Reads also require a void to follow its target in native order, so a void recorded before the record it targets cannot apply.

A void may not target a record that is part of the contribution history the surviving records currently form, so recovery cannot suppress a current revision or approval. If a surviving record's `previous` names a voided comment, reads keep failing closed and name that record; void it explicitly as well, or deliver a revision that repairs the chain. A directly written void that would suppress the surviving history is inert: reads stay healthy, the void is listed in `review.recoveries` with `applied: false` and its refusal reason, and a warning names it. A void is a repair of a broken history, so a void applied after the latest approval invalidates that approval: the task returns to `awaiting-review` and a fresh approval is required before integration. Re-running the identical void payload is idempotent.

#### Reference and capability records

A comment that claims a reference or capability record kind but fails its schema makes
only its own entry read `malformed`: `ref` and `capability` reads, `work` and `brief`
keep working and name the anchor in `coverage`, but a `revise` of that key is refused
until the record is repaired. `void-record` repairs it (kittrial-5bb.74). The payload is
the one above, with the anchor as `task` and one of these as `target_kind`:
`reference-entry`, `reference-acceptance`, `capability-entry`, `capability-acceptance`,
`capability-verification` or `capability-alias`. `ref get KEY` (or `capability get KEY`)
gives the anchor as `native_id`; on the host, read the comment's `id` and exact `text`
from `bd export --all`, as in the scan above.

- **Same command, same authority.** The host command, the allowlist check before any
  read, the payload binding, the idempotent retry and the refusal of a reused
  operation ID or a second void of one target are the review void's. Reads trust a void
  by the same rule (`recovery.records`). Like a contribution-review void it is one
  appended native comment and writes no host journal: only the integration-revert
  retraction is journaled, because it must prove that the host issued the revert.
- **What a void applies to.** A void applies only to a comment the entry cannot read:
  one that fails its kind's schema (a BOM or CRLF lookalike of a v1 prefix included),
  belongs to another anchor or key, or holds a revision, or the acceptance evidence for
  a revision, that an **earlier** comment of the same kind already holds. Of a
  conflicting or duplicated pair, only the later one can be voided: the writer never
  writes a second holder, so the earliest is the only one it can have written, and a
  void cannot itself be voided. Acceptance evidence is live only when its stored native
  author is a live configured operator AND matches the record's own `operator` - the same
  rule the readers use (`keyed_entries.evidence_is_live`); anything else is inert. Inert
  evidence is not a holder of the place, so it is the voidable record and the operator's
  live evidence beside it is the protected one (kittrial-5bb.92 review
  `plant-protected-by-void-rule`; the void rule uses the reader's definition, review
  `void-rule-live-definition`). A well-formed record the entry
  reads is refused at write and ignored on read. A void repairs history and never
  withdraws a decision: to replace an entry, revise it and accept the new revision, or
  retire the key.
- **Removing and re-adding an accepting operator.** `operators remove` makes that
  operator's evidence inert: the entry reads `draft-only` with `acceptance_inert`, and
  their sole evidence can be voided by another operator while they are removed. Re-adding
  the operator makes the evidence live again, so the void names a well-formed record the
  entry reads: it stops applying, the evidence returns, and the read carries a
  `void-refused` warning. If, while the first operator is removed, a second operator
  accepts the same revision with a DIFFERENT decision, the shown acceptance is the second
  operator's; re-adding the first flips the shown acceptance back to theirs (earliest in
  native order) and later accepts are refused with `conflicting acceptance evidence for
  one revision` - the way out is to void the later evidence. `requirement-backfill` reads
  the same live filter, so a backfill by another operator while the first author is
  removed writes a second evidence comment (kittrial-5bb.92 review
  `void-rule-live-definition`).
- **The earliest-holder cross-check is a consistency check, not a security boundary.**
  The earliest holder is established by **both** bd's native (stored `created_at`) order
  and comment-id (UUIDv7) order. An edit of `created_at` alone is visible because the two
  orders then disagree. Someone who can write the native database can rewrite the comment
  `id` too, make the orders agree, and leave the legitimate record as the later - and so
  voidable - holder. It raises the cost of a forgery and surfaces a partial one; it does
  not close the hole and a repaired ledger is not proof of authorship
  (kittrial-5bb.92 review `order-check-limits-and-rollback`).
- **When the two orders disagree.** The history is conflicted, **no** void of that place
  applies, and the kit has no command that repairs it: both holders stay. The operator
  stops, reads the anchor natively (`bd show ANCHOR --include-comments`), decides which
  record is genuine, and repairs the stored order from a native backup or with the native
  tooling (recording the reason on the project), then re-reads. Do not guess, and do not
  void either holder to force a state the ledger cannot justify.
- **What readers show.** The entry reads as if the voided comment were absent, and its
  `warnings` carry `record-voided`. A void written around the host command is reported
  instead: `void-invalid` (malformed, stale, out of order, or not written by a
  configured operator) or `void-refused` (it names a record the entry reads, the
  earliest holder of a revision, or a record of another kind). The anchor stays hidden on every surface, because all its
  comments are kept.
- **Writes agree.** The endpoint gives contributor writes the allowlist, so `ref
  revise` and `capability revise` see the same entry `get` shows once the void applies.
- **Revocation.** After `operators remove`, that operator's voids stop applying here too
  and the entry reads `malformed` again; re-adding the operator restores the repair.
  Without `--confirm-revoke`, `operators remove` counts the operator's voids of
  reference and capability records that apply today and names the entries whose
  reading changes (for example `example/reference calendar.trading draft-only ->
  malformed`). Each list is capped at five entries with `(+N more)`; add
  `--all-revoked` to the same command to name every affected entry
  (kittrial-5bb.92).
- **Reconcile agrees.** `reference-reconcile` and `capability-reconcile --disposition
  complete` read the allowlist too, and refuse an anchor whose every record is voided,
  as they refuse one whose propose never posted its record.
- **Rolling back below this kit.** An older kit's reference and capability readers do
  not read voids at all, so a repaired entry reads `malformed` again there (only that
  entry). The anchor stays hidden. A review read of the anchor, if one reaches it, lists
  the void among ignored operator void comments. An older `void-record` refuses these
  target kinds before any write. An older kit also counts every acceptance evidence
  record with no author rule, so on an entry where this kit wrote the operator's own
  evidence beside an inert plant for one revision, the older kit refuses any further
  accept with `conflicting acceptance evidence for one revision` and cannot void the
  plant (it still reads the plant as a holder). Reconcile that entry natively or restore
  from a backup; rolling forward to this kit restores the repair with nothing to clean
  up (kittrial-5bb.92 review `order-check-limits-and-rollback`). No sidecar path is
  added, so backups restore on either kit, and rolling forward restores the repair with
  nothing to clean up.
- **Web coordinator acceptance and capability attestation (kittrial-5bb.213).**
  Acceptance evidence (`Kind: reference-acceptance-v1`, `Kind: capability-acceptance-v1`)
  and capability verification attestations (`Kind: capability-verification-v1` with
  `submitter.identity: "attested"` and a non-zero 40-hex `commit`) recorded by a web
  coordinator (`usr_<16hex>` or `agent_<16hex>`) stay live if that coordinator is later
  demoted or has their agent's coordinator grant removed (`acceptance_inert: false`,
  `verification_state: "attested"`), while their next coordinator write or replay is
  refused (`403`). Keeping an attestation's `attested` label after author demotion or
  grant removal is safe because it is honestly labelled `attested` (`trusted: false`,
  `checkout_validated: false`) and never clears a trusted host failure (`drifted`): only a
  trusted `admin.py capability-verify --repo <PATH>` pass (`submitter.identity:
  "verified"`) at an integrated commit clears an open failure. On rollback to a kit before
  kittrial-5bb.213, an agent whose stored `scopes` or working credentials include
  `'records'` reads as `scopes_source: "unknown"` (`scopes: null`) on that older kit until
  an explicit scope list recognized by the older kit is set.
- **Limits.** A record of a version this kit does not read (`Kind: reference-entry-v4`,
  `Kind: capability-entry-v2`) or of an unknown kind of the family cannot be a void
  target: the target must claim a prefix this kit reads for the declared kind (v1, and
  v2 and v3 of `reference-entry`), exactly or through the BOM/CRLF view the readers use.
  It stays `unsupported` (or `malformed`) until a kit that reads it handles it. A
  `reference-entry-v3` record whose authority type this kit does not know is not a void
  target either ([below](#reference-entries-that-point-at-a-decision)).

#### Attested reference entries
A reference entry whose authority is an `attestation` records an operational fact: who
observed or stated it, when, on what basis and how ([CLI contract](CLI_CONTRACT.md#ref-the-reference-catalog)).
The kit cannot check such a fact against anything, so the acceptance carries the
weight.

- **Who writes what.** Any contributor may propose or revise an attested draft (`ref
  propose`, `ref revise`). Only `admin.py reference-apply` accepts one. Until then
  every read marks it: `state: draft-only`, `authority_kind: attested`,
  `authority_accepted: false` and an `authority_note` that starts `NOT ACCEPTED.`
- **What the operator must show.** On top of the ordinary acceptance rules, an attested
  revision is accepted only when all of these hold. Each refusal is made before any
  write.
  1. `acceptance.evidence` is one line saying what you did to check the fact: you
     re-ran the check (command, host, date), or you confirmed the statement with the
     person named in `by`. The kit checks that the line is there, not what it says.
  2. `acceptance.decision_id` names an existing issue of type `decision` or labelled
     `decision`. The kit checks only that: the issue may be closed, and it may be one a
     contributor created or an ordinary task a contributor labelled `decision`. Whether
     it is a real decision is yours to check (the known limit tracked as kittrial-5bb.87).
  3. For an `owner-statement`, the identity in `by` is one of `acceptance.owners`,
     written the same way.
  4. `review_by` is in the future and at most 6 months after `observed`.
  5. `observed` is not in the future and not more than 6 months old. An older
     observation is refused: check the fact again and revise the entry first.

  "Today" in rules 4 and 5 is the server's UTC date. East of UTC, a local date can be a
  day ahead of it until 00:00 UTC, and an `observed` of that date is refused as later
  than today; the refusal names the UTC date.
- **Past its review date.** An accepted attested entry whose `review_by` has passed
  still reads `state: accepted`, with `due: expired`, like any entry. Its
  `authority_note` then says `PAST ITS REVIEW DATE`: check the fact again, revise the
  entry with a fresh observation and review date, then accept that pending draft.
  A fresh accept of an already live accepted revision is refused. Acceptance made
  inert by removal of its operator is different: a currently listed operator may
  accept the newest revision again to repair its acceptance evidence.
- **Many at once.** Put the reviewed drafts in one batch (`items`) under one decision.
  An item that fails a rule above is reported `refused` with its reason, and the others
  are still accepted.
- **Revising an older draft to an attestation.** A draft written with a `repo-path`
  authority and no commit cannot be accepted. Revise it with `ref revise`, giving the
  same content and an `attestation` authority, then accept that revision.
- **A rule nobody observed.** A working rule that nobody observed and the owner did not
  state is neither basis. Record it as a decision issue and give the entry a `decision`
  authority that points at it ([below](#reference-entries-that-point-at-a-decision)).
- **Record version and rollback.** An attested revision is stored as
  `Kind: reference-entry-v2`; every other revision stays v1. A kit older than this one:
  - does not serve an entry that holds a v2 revision. Such an entry reads
    `unsupported` when its anchor also holds a v1 record: an earlier v1 revision, or
    acceptance evidence, which stays v1, so every accepted attested entry reads this
    way. An attested draft that was never accepted and has no v1 revision reads as an
    anchor with no record yet, and `ref get` of it is refused, naming the key. Both
    are named in `coverage`, and every other entry reads as before;
  - loses a whole entry to one contributor's draft. Any contributor can revise an
    accepted v1 entry with an attestation; that draft is a v2 revision on the same
    anchor, so the older kit reads the WHOLE entry `unsupported`, its accepted v1 record
    included, until roll-forward. No operator step is needed to cause it. This kit keeps
    serving the accepted record and shows the draft as `proposed`;
  - cannot write to such an entry, void its v2 records or release its anchor, and
    refuses a new propose of its key;
  - backs up and restores a project that holds v2 records exactly as before: the
    records are native comments, and no sidecar path is added.

  So after a rollback the attested facts are not available until the kit is rolled
  forward, and no record is lost or rewritten in between. One thing can change: the
  older kit does not treat a never-accepted attested draft's anchor as a record anchor,
  so there a contributor can reopen, claim and close that row and add a plain note to
  it. Its status and assignee can therefore differ after roll-forward; its labels and
  records cannot (label replacement and a raw v2 comment are refused). Do not "repair"
  such an entry with the older kit.

#### Reference entries that point at a decision
A reference entry whose authority is `{"type": "decision", "id": ISSUE}` records a rule
the project set for itself: how a release is made, what runs first. Nobody observed it
and the owner did not state it, so it is not an attestation; the decision issue is where
it was set ([CLI contract](CLI_CONTRACT.md#ref-the-reference-catalog)).

- **Who writes what.** Any contributor may propose or revise such a draft; the id must
  name an existing issue of type `decision` or labelled `decision`. Only `admin.py
  reference-apply` accepts one, singly or in a batch. Until then every read marks it
  `state: draft-only`, `authority_kind: decision`, with a note starting `NOT ACCEPTED.`
- **What the operator must show.** On top of the ordinary acceptance rules (`review_by`
  set, in the future and at most 24 months ahead), each checked before any write:
  1. `authority.id` still names an existing decision issue.
  2. `acceptance.decision_id` names an existing decision issue. It may be the same
     issue as `authority.id`.
  3. `acceptance.evidence` is one line.
- **What the kit does not check, and why.** It checks that the issue exists and is a
  decision, and nothing about who wrote it or whether it is closed. Over SSH an actor
  name is self-declared: a contributor can create a decision issue, close it, and do
  both under an operator's name. A rule requiring "closed" or "created by an operator"
  would look like a control without being one. The control is that only an allowlisted
  operator accepts, on the host route: read the decision before you accept an entry
  that points at it. The limit is tracked as kittrial-5bb.87 and kittrial-5bb.106.
- **If the decision issue goes away.** A read never looks the issue up again, so an
  accepted entry keeps reading `accepted` if its decision issue is later deleted or
  loses its type. The next `ref revise` that keeps that id, and the next accept of a
  draft that carries it, are refused, naming the id. Revise the entry to point at the
  decision that sets the rule now, then accept that revision.
- **Revising an older draft.** A draft written with a `repo-path` authority and no
  commit cannot be accepted. Revise it with `ref revise`, giving the same content and a
  `decision` authority, then accept that revision.
- **Record version and rollback.** A decision revision is stored as
  `Kind: reference-entry-v3`. Attested revisions stay v2 and the rest v1. A kit older
  than this one behaves towards a v3 revision exactly as a kit older than the
  attestation authority behaves towards a v2 revision
  ([above](#attested-reference-entries)): it does not serve the entry (`unsupported`
  when the anchor also holds a record it reads, an anchor with no record yet
  otherwise); one contributor's v3 draft makes it read a whole accepted entry
  `unsupported`; it cannot write to, void or release such an entry; and its backup and
  restore are unaffected. Nothing is lost; roll forward to read them.
- **Design documents (kittrial-5bb.418).** A `design.<scope>` entry carries its document
  (a `repo-document` authority, [CLI contract](CLI_CONTRACT.md#ref-the-reference-catalog)). The
  bytes are kept in the project's `.task-files` store, journaled as a task-file entry of direction
  `design` on the entry's anchor, so `task-files verify`, the backup's `NAME.task-files` copy,
  `restore-new` and the project's byte limit cover them, and `task-files purge` never removes one
  (its anchor is a closed catalog row by construction). `task_files.max_design_documents` (200)
  bounds how many distinct documents a project holds. The server-derived index is a reserved
  `Kind: design-index-v1` comment on the anchor. An accept of a design revision re-reads the
  stored bytes: a missing or changed file, or a differing index beside the derived one, refuses it,
  naming the cause; repair the store from a backup, or remove the stray record with the host
  procedure for an orphan record. A propose or revise that is refused removes the bytes it stored;
  one whose native write is uncertain keeps them for its retry. A host fault in between (a timeout
  or a disk error before the operation's pending receipt is written) can leave stored bytes that no
  entry names: they count toward nothing, `task-files verify` lists them as orphans, and
  `task-files purge` removes them once they are a day old. **Rollback:** a kit before this one reads a repo-document
  revision `unsupported` (as for any later authority type, below); its `task-files verify` and
  backup report the `design` journal entries as entries it cannot read and do not copy their
  bytes, and its purge refuses to run while they are there, so nothing is removed. Back up on
  this release before a rollback, and roll forward to read the entries again.
- **Verifying design documents.** A lane runs `trace --verify --payloads checks.json` in a
  checkout; `admin.py design-verify PROJECT --actor NAME --file checks.json` records each check as a
  trusted `Kind: design-verification-v1` record when NAME is on the operator allowlist or the
  `verifiers` list (both read strictly, as for `capability-verify`). A pass marks the accepted
  revision `verified`; a fail marks it `design-drift` (`trusted: true`). Members who may propose can
  also file unverified reports (`trace --verify --record`, or the web route), which can open a drift
  that says `trusted: false` and names who reported it. Removing an actor from the verifiers list
  makes its records stop counting. A trusted re-check clears a drift; otherwise the way out of a drift
  on a pinned commit is a revision. `admin.py design-verify` exits 1 when it refused any item.
- **No further version for a new authority type.** Version 3 is the last one an
  authority type needs. A v3 revision whose authority type this kit does not know (one a
  later kit added) makes its entry read `unsupported`, with the warning `authority type
  NAME is newer than this kit`. It is not malformed: it cannot be a void target, the
  entry takes no write, and its anchor cannot be released.
  - **Only a record that is valid everywhere else counts.** The comment must start with
    the exact `Kind: reference-entry-v3` line (a BOM or CRLF variant does not count) and
    be the canonical bytes of a v3 record whose every field outside `authority`
    validates, content hash included, with an `authority` object whose `type` this kit
    does not know and which is shaped like a type name: lowercase letters, digits and
    hyphens, starting with a letter, at most 32 characters. `Decision`, `repo-path ` with
    a trailing space, a blank, a control character or markup is not a later kit's type,
    and reads malformed. The record's `key` must also belong to the anchor it is on. A
    later kit may put anything inside `authority`; it may not change v3 anywhere else.
  - **Everything else is malformed, and a void repairs it:** a stray or hand-typed
    comment, a typo in the type of a broken record, a wrong hash, a BOM or CRLF variant.
    So a line of garbage on a genuine entry never freezes it.
  - **What to do with one.** If a later kit wrote it, install that kit. The warning
    cannot tell such a record from one built by hand on the host to look like it, and
    for a made-up type no kit will ever read it. If you have established that it is not
    a later kit's record, this kit has no command for it: use the last-resort host
    procedure under [a duplicated record key](#a-duplicated-record-key) (strip the
    anchor's labels with the native tool, then propose the entry again), and record what
    you did.

#### Orphan anchors

`ref propose` and `capability propose` create the entry's anchor, close it and post
revision 1 inside one locked operation. If that write stops in between, the anchor holds
no record: readers report it as an incomplete anchor, every other operation is refused
the key, and if it stopped before the close the row is open and claimable in `work`. Only
the same operation's retry, with the identical payload, finishes it. When that payload is
lost, release the anchor:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime anchor-release PROJECT --kind reference --issue-id ANCHOR --actor OPERATOR --reason 'original payload lost'
```

- It checks the operator allowlist before any read. It refuses a row that is not an
  anchor of that kind, or that still holds a live record. An anchor whose every record an
  applied void names holds none, so the same command frees it. An anchor that holds a
  well-formed record is released only as a named duplicate of its key, with
  `--duplicate` ([a duplicated record key](#a-duplicated-record-key)).
- It marks the pending receipt that the row's `request:` label names as `released`, with
  the audit, so that operation ID is settled.
- It closes the row if it is open, adds one plain audit comment, then removes the state,
  `request:` and `request-content:` labels and, last, the lookup label, which frees the
  key. The type label stays, so an anchor with voided records stays hidden, and a row
  that never held a record reads as the ordinary closed task it already was.
- Each step is skipped when it is already done, so a re-run after an uncertain write
  finishes the release. Once the lookup label is gone the row is no longer an anchor, and
  a re-run is refused.
- It is a host command only. Over SSH the endpoint actor is self-declared, so nothing
  that rests on the operator allowlist is offered there.

On an older kit a released row holds no key either, and it is never claimable:
- a row that never held a record is the ordinary closed task it is on this kit;
- an anchor whose records were voided stays hidden as a task, but that kit does not
  read voids, so its catalog lists it as a `malformed` entry (with no key) in `coverage`
  and counts it as `malformed` in the `work` attention block until the kit is rolled
  forward.

#### Operator removal and restore policy

`admin.py operators remove OPERATOR` is a revocation, not a cleanup: the existing review and keyed-record voids that operator authored stop applying on read, the incident is reported as unreconciled again, and re-adding the operator restores those dispositions. The same holds for the requirement-proposal dispositions, owner decisions and contribution settings they recorded; the refusal names the proposals and settings that change (see "Requirement proposals" above). Every affected list in that refusal is capped at five entries with `(+N more)`; `operators remove OPERATOR --all-revoked` names all of them instead. Because that destroys recorded dispositions, `remove` refuses unless `--confirm-revoke` acknowledges the consequence.

The allowlist is deployment configuration rather than a native Beads object, so each project's complete coordination sidecar records the allowlist in force at backup time. **A restore does not re-grant it by default.** The allowlist is authority for *every* project on the deployment, so a backup taken before `operators remove ACTOR --confirm-revoke` would otherwise silently restore that actor's authority deployment-wide — including for projects the backup has nothing to do with. `restore-new` therefore restores the native records, the coordination sidecar and the operation journal, but leaves the deployment allowlist untouched. When the backup records operators this host does not list, the command prints them by name, states that they were **NOT** restored, and explains that void records they authored stay inert on the restored project until authority is granted again. Nothing is deleted: the void comments and their `original` bytes are intact, and they apply again as soon as the actor is deliberately re-added.

To re-establish the recorded authority, re-grant it explicitly, one actor at a time:

```
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime operators add OPERATOR --actor OPERATOR --reason "why this operator is re-granted"
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime operators list
```

Or re-run the whole restore with `--restore-operators` when the entire allowlist recorded in the backup is intended to be in force again, for example on a replacement host:

```
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime restore-new example examplerestore --restore-operators --actor OPERATOR --reason "replacement host, re-granting the recorded allowlist"
```

The `--actor`/`--reason` on `restore-new` are recorded on every re-grant the restore makes in the authority-changes audit, exactly as on `operators add`/`verifiers add`; a re-grant without them records a null operator and prints the sentence saying so (kittrial-5bb.192). `--restore-operators` is additive only (it never removes an entry) and prints exactly which entries it re-granted. `--restore-operators` and `--restore-verifiers` are the last step of `restore-new`, after the coordination files and the operation-journal snapshot are restored (kittrial-5bb.142). They are the only step that takes the deployment lock, and both lists are re-granted under one wait for it (kittrial-5bb.144). The restore still completes, but nothing is re-granted, in two cases: another change holds the lock past its 10-second wait, or `authority-changes.audit.json` is damaged (a re-grant is an add, and an add is refused while the audit is damaged; move the file aside first, then run the printed commands):

- **Exit status 3** means the restore is complete, but the authority asked for was not re-granted (kittrial-5bb.144; kittrial-5bb.142 exited 0). A script running `restore-new ... --restore-operators && next-step` therefore stops at status 3. All codes: [Exit codes of `restore-new`](#exit-codes-of-restore-new).
- **The warning is the last thing the restore prints**, on stderr, after `Restored only into the newly created project` and anything else on stdout. It names both lists (`WARNING: the restore is complete, but deployment authority the backup records was NOT re-granted: operators (--restore-operators): ...; verifiers (--restore-verifiers): ...`) and the cause (the lock, or the damaged audit and how to move it aside). It then gives one exact, shell-quoted `admin.py --root ROOT operators add ACTOR --actor OPERATOR --reason TEXT` (or `verifiers add`) command per entry - with the operator and reason the restore was given where it had them, so following them does not leave the unattributed entry the audit warns about - and the `backup-authority` command below, and ends with `restore-new exits 3: ...`.

Run the printed commands; do not repeat the restore, which is refused because the destination now exists. When a part of the backup failed too, the restore ends with 4 and the warning ends without the exit status. Before kittrial-5bb.142 such a refusal ended `restore-new` with exit status 1 and a half-restored destination: the operation journal and the other list were not restored either.

A failure in the operation-journal step (after the destination exists) still ends `restore-new` with the failure notice and status 1, and re-grants nothing, because the authority step comes after it. A backup with no coordination sidecar records no operators or verifiers: with either flag, `restore-new` says so and re-grants nothing.

**What a backup records, afterwards.** `operators list`, `verifiers list` and `backup-status` show only this installation. To compare a backup with it, at any time and without changing anything, run:

```
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime backup-authority PROJECT
```

It prints JSON naming the sidecar it read: the canonical one, else the durable last-complete copy, the same one `restore-new` uses; `null` when there is none. For `operators` and for `verifiers` it gives `recorded` (what the backup records), `listed_here` (what this installation lists now) and `not_listed_here` (what `--restore-operators` / `--restore-verifiers`, or `operators add` / `verifiers add`, would re-grant). It takes no lock and writes nothing. PROJECT is the backup's project name, the SOURCE of `restore-new`.

It tells three cases apart (kittrial-5bb.145):

- **No such backup.** When `backups/PROJECT` does not exist, it refuses with `No such backup: backups/PROJECT does not exist` and exit status 1. A mistyped name no longer reads as a backup that records nobody. An invalid project name is refused as a name first.
- **Damaged sidecar.** When a sidecar copy exists but neither the canonical sidecar nor the last-complete copy is usable, it refuses with exit status 1. The message names each copy and why it cannot be used (not valid JSON, not a schema-1 sidecar, a status other than `complete`, a symlink, unreadable), and says the lists cannot be trusted. When the canonical copy is unusable but the last-complete copy is fine, it answers from the last-complete copy and lists the copy it passed over, and why, under `unusable`. It always answers from exactly the copy `restore-new` would restore from (kittrial-5bb.150):
  - A good canonical copy is used even when the last-complete copy is a symlink; the symlink is listed under `unusable`.
  - A symlink that `restore-new` would reach and refuse makes `backup-authority` refuse too.
  - A FIFO or device in place of a sidecar copy is reported as not a regular file at once; reading it never blocks.
- **No sidecar at all.** A legacy backup answers `sidecar: null`, empty lists and a `note` saying it records no operators or verifiers, with exit status 0.

Passing `--restore-operators` is an explicit authorization decision: after a revocation, do not pass it "to make the restore look complete" — a revoked operator stays revoked until an operator re-adds them by name. The native backup preserves the original comment and the void comment; the sidecar preserves the authority reads would need to apply it, so a restore still preserves both the original and its disposition, with the authority decision left where it belongs: with the deployment operator.

### Optional scheduled backup

For an externally supervised, unprivileged foreground service and its scheduler
commands, see [the office service runbook](OFFICE_SERVICE.md). The user-systemd
timer below applies to deployments that use a user systemd manager.

Two defaults of that service are worth stating here, because both are the
conservative direction and both are easy to mistake for a fault:

- The web service sends **no `Strict-Transport-Security` header by default**.
  The header would pin a browser to HTTPS for the host, which a first install
  with a self-signed certificate must not force, and an office behind a reverse
  proxy may not want. An operator who wants it sets
  `"strict_transport_security": true` in the private office service JSON; it is
  then sent on HTTPS answers only, and it is **never sent at all** unless the
  setting is on. A browser that has seen the header remembers the host for its
  `max-age` (a year for the value sent here) after the setting is turned off
  again, and while it is on a certificate error on that host cannot be clicked
  through, so turn it on once the host name and certificate are settled. See the
  runbook for the setting and the reasons.
- A fresh runtime's `health` (and `tools/office_verify.py`) **exits 1 with
  `backup=unknown`** until the first backup completes. That is the intended
  reading, not a distinct exit code: run `backup --all`, then ask again. The
  line carries a bounded `reason=...` naming why a precondition is missing,
  including when another service holds the web port.
- **Restart the web service after installing a new release, before verifying
  it**: a still-running older child answers the port with its own build id, so
  `health` and `tools/office_verify.py` from the new release read `web=down`
  with a reason naming the older build id. That is the install's normal state
  between installing and restarting, not a fault and not a reason to change the
  port.

Edit `templates/beads-backup.service` for the installation paths, then copy it and `templates/beads-backup.timer` into the service account's `~/.config/systemd/user/`. Its `ExecStart` uses `backup --all`, so the one timer covers every project initialized in that runtime, including projects added later, and every run writes the `backup-status.json` record described above. Enable with `systemctl --user daemon-reload` and `systemctl --user enable --now beads-backup.timer`. Check `systemctl --user list-timers`, the service journal, and `backup-status --require-complete`; lingering must already be enabled for unattended operation. The timer performs same-host backup only. Configure off-machine copying, its completeness gate and retention separately; the timer does not copy anything off the host. These templates do not replace an existing team's backup schedule, and an existing installation that already runs a long-sync wrapper for this runtime keeps it. Once this kit's native step is deployed, that wrapper's monkeypatched `run_bd` and its `--timeout` ceiling are dead code: `admin.py backup` performs the native step itself through the Dolt SQL client (bounded by the 30-minute ceiling), and the wrapper's `dolt-backup-state.json` marker is no longer written or read by the kit.

`add-project` reads every installed `~/.config/systemd/user/beads-*backup*.service` unit for the account — `beads-backup.service` is only one of the names a deployment may use — and reports factually which units it read. It states that a `backup --all` unit covers every project; a recognised long-sync wrapper for this runtime is reported as covering only the projects its `--project` arguments name (a wrapper that names no project is not coverage of anything), because a project added later needs another wrapper line. Where no unit covers the project it prints, each under its own label, the shell command that runs a backup of every project now (`PYTHON KIT/admin.py --root ROOT backup --all`, as the service account pastes it), the `ExecStart` line for a schedule (a line of the unit file, not a shell command, with the unit directory it goes in) and the check to run afterwards (kittrial-5bb.200: it used to print the `ExecStart` line alone, which pasted into a shell answers `Permission denied`). It prints the exact `ExecStart` to add when a unit that names projects individually does not cover every project (a project list is replaced with the durable form; named projects and `--all` are never combined in one command) and never steers an operator off an existing wrapper. An absent or unreadable unit is reported as no coverage rather than assumed fine, and a unit that runs the backup through `sh -c` is deliberately still reported as not backing up the runtime: only a recognised `admin.py` or wrapper `ExecStart` can be attributed to this runtime with certainty, and a wrong "already covered" answer could leave a project silently off the schedule, so the conservative direction is the safe one (it can prompt a double-check, never hide a gap). It reads the unit files only — it never edits, installs or enables a unit — and systemd drop-ins (`*.service.d/*.conf`) are not inspected, so the report is about the unit files themselves and not about a drop-in override.

### Local and Windows clients

Use `client.local.example.json` for explicit Linux same-host execution, under an account with access to the runtime. Use `beads.cmd` on Windows or `sh beads.sh` on POSIX from any directory. The wrappers take the same required config/project/actor arguments as client.py; no PowerShell execution-policy change is required. See [operational examples](OPERATIONAL_WORKFLOW.md).

Installed kit provenance is read only from the adjacent non-executable `provenance.json`
manifest. A clean archive may commit the explicit placeholder source identity
`unknown`; it must not commit the SHA of an earlier revision. A release build generates
the manifest outside the source archive after selecting the exact archive revision:
`{"schema_version":1,"component":"orchestra-kit","version":"...","source_commit":"<40 lowercase hex>","build_id":"<immutable build id>","files":{"VERSION":"<sha256>","client.py":"<sha256>","version.py":"<sha256>"}}`.
The `files` map binds the identity to the packaged bytes (excluding the manifest
itself). Installation copies the manifest and those files as one artifact and validates
every digest before use. Only `unknown` or a complete 40-character lowercase source
commit is accepted. Missing, malformed, stale, or mismatched manifests report
`source unknown`; the client never imports adjacent Python modules, consults ambient
`ORCHESTRA_SOURCE_COMMIT`, or infers identity from a parent Git checkout.

## Maintenance

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime service status
journalctl --user -u beads-team.service -n 50
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime service restart
```

If a client times out, inspect the task before retrying a mutation: the write may have committed. Do not replace a lost response with an assumed failure.

To retire the service, back up first, then `systemctl --user disable --now beads-team.service`. Preserve the runtime until recovery is no longer needed. Remove only the exact unit installed for that deployment and run `systemctl --user daemon-reload`. Linger is an account-wide setting: leave it enabled if other user services need it.

### How long the audit keeps events

The web service keeps ONE audit list for the whole installation: every account, agent,
credential and project event, with who, when and the outcome (`http_auth.audit`; never a
secret or a payload).
- **Where it lives:** in the service's state file (`--state`, for example `http-state.json`),
  and so in every backup of it.
- **How much:** the last `AUDIT_LIMIT` = 10,000 events, for all projects together. Older ones
  are dropped first, so how far back it reaches depends on how busy the service is.
- **What reads it:**
  - a project's "Recent activity (audit)" panel (`GET /v1/projects/{id}/audit`), which also
    lists its granted agents' events (kittrial-5bb.365);
  - an agent's History (on Agents, and on the project's Agents page).
- **When events have gone:** the History says older history is no longer kept, rather than
  show a partial list as whole.
- **Keeping more:** copy the state file's `audit` list before it rolls over; the kit does not
  ship a longer archive.

### Leftover atomic temporaries

Most coordination files are written with a temporary file beside the target and one
`os.replace` (`coordination.atomic`). Since the 2026-10-13 kit a shared writer names its
temporary uniquely - `<name>.tmp-<pid>-<16 hex>` - so two writers never truncate each
other's file; a private family (mode 0600) keeps the fixed `<name>.tmp`. A crash between
the temporary's creation and its rename leaves the temporary behind. Readers that list a
family by `*.json`, or read one record by its exact path, never see it; the readers that
enumerate every name are listed below.

Remove the leftovers, older than an hour, from one project's own directory and families:

```sh
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
    sweep-temporaries example
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
    sweep-temporaries example --dry-run          # name them, remove nothing
python3 /home/beads/beads-team-kit/admin.py --root /home/beads/beads-runtime \
    sweep-temporaries example --min-age-minutes 120
```

Only a name `coordination.is_temporary` recognizes exactly, only a regular file (a symlink
or a directory that merely wears the name is left alone) and only one older than the bound;
each directory it sweeps must be a real directory, so the sweep cannot be pointed outside
the project. It sweeps the project directory itself (where the single-file records -
`.sessions.json`, `.merge-context.json`, the guidance pair - leave their temporary) and
each family subdirectory. `--min-age-minutes` refuses a bound under 5 minutes: a live writer
renames its temporary within one write, and only an old file is a crash's leftover. The
command reads no tracker, takes no lock and calls no `bd`, and it rewrites nothing. Deleting
such a file by hand is equally safe: it is a temporary, never a record.

**Which readers enumerate a family, and what a leftover temporary does to each:**

| Family (reader) | What it does with `<name>.tmp-<pid>-<hex>` |
| --- | --- |
| `.lifecycle-voids` (`lifecycle_voids.read_journal`) | Enumerates every name and skips both the fixed `.tmp` and anything `is_temporary` recognizes, so a leftover is ignored and the family stays readable. |
| `.web-lifecycle-marks` (`web_lifecycle_marks.read_journal`) | Enumerates every name and requires `[a-f0-9]{64}\.json`; ANY other name, a temporary included, makes the whole family read `invalid` (fail-closed). Its writer uses the private `mode=` form, so the unique shape this sweep removes is not produced there; the fixed `<name>.tmp` a cut there can leave is not a shape this sweep removes. |
| `.coordination-requests`, `.handoffs`, `.handoff-requests`, `.handoff-recoveries`, `.requirement-requests`, `.requirement-backfills`, `.integration-reverts`, `.assignee-followons`, `.reference-requests`, `.proposal-requests`, `.capability-requests`, `.open-item-requests`, `.requirement-owner-requests`, `.owner-answers`, `.delegations` | Read by one exact path, or listed through `*.json` (a temporary ends in hex, so `*.json` never matches it): a leftover is invisible to every one of them, including `admin.py backup`. |
| `.history-snapshots` (`briefing.py`) | Read by the exact `<digest>.json` a cursor names; never enumerated. |

## Repeat validation

Local checks: `python -m unittest discover -s tests -v`.

The [native bd test inventory](REAL_BD_TESTS.md) lists the test targets skipped
without the native tracker and gives the koopa operator's command to run them.

Create two disposable projects and run the integration suite with an unused restore destination:

```sh
python tests/integration.py --config client.local.json --project testone --other-project testtwo --restore-project testrestore --output reports/local-integration.json
```

This restarts the configured server and creates synthetic records. Run it only on a disposable deployment, never a live team server. It checks two independent SSH clients, concurrent claims/comments, project separation, rendered corrections, restart and backup restoration.


## Requirements baseline backup and restore boundary

Named snapshots live in `.requirements-baselines/NAME/` as immutable canonical
`snapshot.json`, `BRD.md` and `receipt.json`. `current.json` binds the last installed
name and receipt hash; a restore's `source.json` binds unchanged source history
to the destination. Source snapshot/receipt/Markdown bytes are never renamed
inside their contents. A later destination cut is new history. The normal explicit
coordination sidecar backup includes every complete named snapshot and validates
all file hashes, exact references, governance history and current-pointer binding.

HTTP changes reads use the existing BRD state projection and neutral author
names. In `/brd`, requirement lists and `/brd/changes`, viewers and contributors
see state `account_id` with a neutral author name, but no state `operation_id`.
The baseline receipt read hides both `account_id` and `operation_id` from them.
Current editors retain both identifiers in states and baseline receipts. The member receipt is a presentation copy: its retained
hashes identify the original frozen artifacts, not the redacted JSON object.

An unfinished `.pending-*` cut or missing current-pointer write **stops backup**.
The backup failure report and its saved `backup-status` reason name the project,
stage and exact-retry command. `backup-status` also reports live pending stages
under `baseline_stages`, even when the last run predates the interrupted cut;
the host `setup-status` report includes the same diagnostic. The web `/setup`
page does not render these fields. These reads never repair a cut.
Run the displayed `http_client.py call POST` command from the kit directory using
`ORCHESTRA_HTTP_URL` set to the server and `ORCHESTRA_OWNER_TOKEN` set to a
current session of the original owner. Set `ORIGINAL_BODY`
to the original JSON body and `ORIGINAL_KEY` to that request's original
Idempotency-Key; neither is guessed from a staged file or internal operation id.
An exact retry resumes a verified saved capture without recapturing today's
requirements. If the original request/session cannot be recovered, or its saved
capture is damaged, preserve the stage and restore a verified complete generation
with the host operator. Do not delete a stage or invent a new request/key.
No backup silently drops a staged capture. Reads list healthy named baselines
independently. A damaged old receipt with a readable unrelated name does not block
a new cut with a different operation identity. A readable matching project,
account and operation still refuses cross-name reuse even if its receipt is
damaged. Unreadable identity, the selected target and a damaged current pointer
still refuse. Do not replace damaged files with today's requirements or
edit their hashes.

Multiline terminal Reasons are blockquoted in new Markdown exports. Previously
frozen exports retain their original exact bytes and receipt hashes, including
the earlier Reason layout; reading, replaying or restoring them never rerenders
them in place.

Restoration validates the entire family before its first write, holds the project
lock while installing it, and creates `.requirements-baselines-restore.json`
before writing baseline files. All baseline reads, exports, comparisons, cuts and
backups refuse while that marker exists. Retry the **same verified restore to the
same destination** to finish it; do not delete the marker. The marker binds the
exact incoming file hashes. Different input or different existing immutable files
refuses. A fresh restore destination is required for conflicting history. Named
files are installed before source binding and current pointer; the marker is
removed only after every written file is read back byte-for-byte. Baseline paths
and files refuse symlinks, reparse points and special files.

A project which has never attempted a terminal requirement change or cut a
baseline creates no new-family sidecar and retains the previous release's restore
compatibility. **After the first baseline cut, backups from this kit are forward
only:** a previous kit refuses the new backup paths. Restore with this kit or a
later compatible reader. To roll back to an older kit, use a verified backup from
before the first new-family write. Do not use an older kit to take backups of a
project with baselines: that kit does not enumerate this family and cannot preserve
it. Keep the compatible kit and complete sidecar/native backup together. This
feature does not authorize deployment or restoration of a live project.

### Interface register mutations and recovery

The program interface register uses native closed anchors and the shared record
journal, not a second database. A configured operator may use
`admin.py --root ROOT interface-apply PROGRAM --actor OPERATOR --file payload.json
[--state PRIVATE_HTTP_STATE]`. Payloads are:

- `draft`: direct-accepted revision 1 with interface content and F3 acceptance
  (`acceptance_state: "accepted"` and `acceptance`). On an existing key or
  `revision != 1`, `draft` is refused and directs the operator to `operation: "revise"`.
- `revise`: draft revision `N+1` (`revision >= 2` and `expected_sha256` of the
  latest stored revision, closed content shape with no F3 `acceptance`/
  `acceptance_state` fields and no caller-supplied `author`/`attribution`). The
  host operator writes the draft on behalf of the stored defining area; both the
  native revision comment and the draft record record
  `attribution: "written by host operator <OPERATOR> on behalf of area <AREA>"`,
  visible in the register (`interface get`/`list`), the program view
  (`interfaces` section `attribution`/`pending_draft`), and native history.
  Unverified attribution (mismatching native author, area, or eligible host
  operator standing) is flagged with an `unverified-attribution` warning in
  register views and refused at acceptance. The active accepted revision remains
  visible while the newer draft is pending; accepting the draft requires a
  separate `accept` call with F3 evidence naming the draft's `revision` and
  `record_sha256`.
- `accept`: accepts a reviewed draft revision with F3 acceptance evidence,
  producing the accepted successor revision (`revision + 1`).

For a breaking revision of an existing key containing `-draft.`, set
`compatibility.change` to `breaking-by-decision` and supply the exact native
`decision_record` ID from the register's program. The issue must have type
`decision` and be readable through the existing program snapshot at both
revision and acceptance time. The ID is part of the content hash and appears in
`interface get` and native history. Use a new key for a frozen interface's
breaking change.

#### Rollout and rollback of breaking-by-decision

The installation setting `interface_breaking_writes` in
`deployment.private.json` defaults to off. Only the JSON boolean `true`
enables new revisions with this value. The switch covers web and host revision
writes, acceptance, and deprecation or recovery that would copy the value into
a new revision. Register reads understand these records with either setting.

A listed deployment operator can inspect or change the switch. Enable it
after every register reader, including the planned rollback version, can read
`breaking-by-decision`. Keep a protected program backup from before the first
new-shaped write.

```sh
python3 admin.py --root ROOT interface-breaking-writes status --actor OPERATOR
python3 admin.py --root ROOT interface-breaking-writes on --actor OPERATOR
python3 admin.py --root ROOT interface-breaking-writes off --actor OPERATOR
```

Before any new-shaped revision has been written, keeping the switch off
preserves compatibility with older readers. Once a revision exists, turning
the switch off stops additional writes of this shape. An earlier reader such
as the kit at `3892e4be` reports the affected anchor as malformed. Reads still
work. Every interface propose, revise, and accept in that program is refused,
including on unrelated keys. A pending transition cannot be completed or
abandoned. Keep a compatible reader in service. To return to an earlier
reader, restore the verified pre-write program backup before downgrading, using
the protected backup and project cutover procedure in this section. Recover
subsequent program writes separately.

`void-record` is an operator repair for malformed or conflicting comments that
meet the void policy. A compatible reader treats a valid
`breaking-by-decision` comment as well formed, so a void cannot erase that
revision for rollback. Valid acceptance evidence also stays protected.

#### Host authority and exact retries

The acting `--actor` must be a plain (non-HTTP-shaped) configured host operator
on `deployment.private.json`'s strict operator allowlist before any native read
and again inside the final mutation lock. `admin.py` refuses reserved
HTTP-shaped (`usr_*` / `agent_*`) and HTTP-look-alike `--actor` values before
dispatch (`reserved_comments.refuse_http_actor`); live defining-area roles and
`--state` apply to owner-backed program links and to stored drafts in the active
unaccepted cycle that were proposed by web coordinators (who must still hold
defining-area coordination authority at acceptance). Within the host operator
trust boundary, a single configured host operator may run both `revise` and
`accept` on the host (just as `draft` writes a direct-accepted revision 1 with
F3 evidence); unlike web acceptance, `admin.py interface-apply` does not enforce
two-person separation between host `revise` and host `accept`. `interface-apply`
requires an initialized project (`.beads/metadata.json` present), refuses
duplicate JSON keys in `--file`, and when `--state` is passed requires an
existing regular file (never a symlink). In addition, `read_json_file`
translates `RecursionError` on deeply nested JSON payloads to a clean
`ValueError` before any write across all `admin.py` commands that read JSON
through it (including `reference-apply` and `capability-apply`, while strict
duplicate-key decoding remains scoped to `interface-apply`; other routes are
tracked under `kittrial-5bb.627`). This host command does not grant any remote
authority. Exact retries with the same `operation_id`, actor, and bytes reconcile
idempotently; fresh `operation_id`s targeting an already-written revision are
refused without writing a new receipt, **except** for `accept` under
`kittrial-5bb.424`:
- **Lost receipt with matching live acceptance evidence:** a fresh `accept`
  with matching `record_sha256` reconciles with **no native write** and writes
  a replacement receipt.
- **Inert earlier acceptance evidence** (for example after an acceptor
  rotation): an eligible acceptor **appends a new acceptance comment**
  (`interface-acceptance-v1` or the kind's acceptance record) for the existing
  revision and writes a receipt — this is not a native no-op.

By contrast, `retire` has no receipt-lost recovery exception: a fresh
`operation_id`, a stale `record_sha256`, or a receipt-lost retry of an
already-recorded retirement is refused, and the operator confirms the recorded
retirement via `get`. Stuck receipts use
`admin.py --root ROOT interface-reconcile`. Register views and the program
view carry `attribution_verified` / `proposed_attribution_verified` (and
`[unverified]` in the web table), which reflect whether the already-named
attribution author is currently on the host operator allowlist without exposing
the allowlist itself.

#### JJBP staging interface drafts

The route ships off. It is confined to the single JJBP staging wrapper and
allows the bound JJBP coordinator to propose a new draft or revise that actor's
own never-accepted draft. The only defining area is `jjbp`. The program
interface mutex, project lock, current program link and exact revision/hash
checks also apply to this route. The program coordinator accepts through
authenticated HTTP after reviewing the exact draft, as a separate actor and
party. Ordinary endpoints and verification or acceptance over SSH continue to
refuse writes.

The deployment operator rolls out the route in this order:

1. Install the kit with the switch absent or off. Have the deployment operator
   inspect the installed wrapper's entire command guard and every branch it
   admits before changing the wrapper or installing the forced line. Preserve
   the guard. Parse `key_projects` as a frozen set and `key_principal` from the
   server's forced-command launch arguments, using the usual endpoint's
   duplicate-principal validation. In the permitted interface branch, call
   `endpoint.execute_jjbp_staging` with the server's runtime root, request, the
   wrapper's own canonical path and both host-parsed bindings. On every other
   permitted branch, pass both of the same bindings to `endpoint.execute`.
   Confirm that every branch refuses projects outside the binding and actors
   outside the principal's registry. The supplied wrapper path must resolve to
   the running Python main file before the endpoint dispatches the request.
   Staging admission checks the running file against the configured wrapper,
   including when it rechecks under the project write lock. Use the staging
   wrapper as the program started by the forced command and inspect the
   resolved target of any symlink used to name it.
2. Inspect the actual forced line with the PM. It must be dedicated to this
   wrapper, with one named principal and exactly the program project and
   `jjbp`. Check that the program's session registry binds the one JJBP
   coordinator actor to that principal. The coordinator actor must stay off
   the deployment operator list. James installs the dedicated forced line.
3. Ensure the installation's service account owns a regular
   `deployment.private.json` at mode 0600 before configuring the route. As that
   account, use
   `admin.py --root ROOT jjbp-interface-drafts --actor OPERATOR --file OPTIONS.json`.
   The options object holds exactly `enabled` (boolean), `wrapper` (absolute
   path to the installed `staging_endpoint.py`), `program` (project ID),
   `principal` and `coordinator` (the exact actor). Stage and inspect the
   configuration with `enabled: false`. Set it true only after the forced
   path and registry bindings have been checked. The command replaces
   `deployment.private.json` at mode 0600 and records the acting operator,
   timestamp and before/after settings in `jjbp_interface_drafts_audit`.
   For read-back, inspect `jjbp_interface_drafts` and its audit in the private
   file as the service account. Keep the host-generated `proof_secret` private.
4. Verify an eligible draft on the dedicated route and refusal of the same
   operation over the ordinary endpoint. Check the native author and
   `proposal_origin` in `interface get` and the PM's HTTP detail read. The
   verified origin appears as text in the program interface table. Confirm
   that web acceptance names the exact reviewed revision and hash.

Each draft has a host-private, signed binding under
`<project>/.interface-ssh-provenance/<digest>.json` (directory 0700, file
0600). The binding ties the route and principal to the program, native anchor,
author and comment, revision and hash. Staging web acceptance requires an
enabled route and the complete matching binding. Turning the route off
blocks staging proposals, revisions and acceptance under the staging authority.
Existing drafts stay readable. Whenever the staging setting does not name this
program and enabled coordinator (absent, disabled, re-pointed coordinator, or
re-pointed program), the lineage decision is made once per target independently
of author type over `(V, target]`, where `V` is the most recent revision
accepted through the operator route (`admin.py interface-apply`) with verified
staging provenance by an independent configured host operator (or revisions
`1..target` when no such `V` exists): any retained binding in scope, or any
invalid or symlinked `.interface-ssh-provenance` directory, blocks web
acceptance for that target. A verified web acceptance does **not** advance `V`,
and an unverified rollback escape-hatch acceptance leaves `V` unchanged so later
web-only cycles of that interface remain blocked and require `interface-apply`
even if the route is later re-enabled. Once a staged revision has been accepted
through `admin.py interface-apply` with verified staging provenance (while the
route is enabled and the binding verifies for an independent operator), later
web-only cycles after `V` are no longer blocked by the earlier binding. After a
rollback or configuration change, a configured host operator (listed in
`deployment.private.json`'s `operators`, without adding the staging coordinator
to `operators` and without `void-record`) may accept a bound target revision or
a ruled Case C operator-authored superseding draft in its cycle via `admin.py
interface-apply` (optionally with `--reason`, single-line plain text); unbound
successors by a web author with standing are refused, no coordinator may accept
its own staged revision (via the hatch or via operator standing), and with no
configured operator `interface-apply` refuses. Every `interface-apply` accept of
a cycle containing bound revisions writes an audit record naming the operator,
revision, target, bound revisions, and reason to stdout, the acceptance receipt,
and a native comment on the anchor (whichever standing passed); completing an
interrupted accept via `admin.py interface-reconcile --disposition complete`
preserves the audit record, `staging_provenance_verified`, and accepting route
and writes the native audit comment idempotently. Lineages without a binding in
scope use the ordinary author standing rule. When the route
is configured, incomplete, missing or edited evidence blocks this proposer from
web acceptance. Retry an uncertain staging write using the same operation ID and
content. An operator must reconcile the lineage when another author has written
its current draft before the staging coordinator can proceed. The audit
directory is included in the coordination backup. Restore it alongside the
original project's native rows and preserve the deployment's private
configuration. Restoring as a new project does not transfer staging authority.

To roll back, use the same operator command with `enabled: false` before
changing the wrapper or kit. The 75ecc0a7, 986aa976 and 5f8c1714 kits read
existing `interface-entry-v1` drafts and their native author. Preserve the original
new-kit backup and the private deployment configuration for a later new-kit
restore. The old coordination validator refuses a sidecar with an
`.interface-ssh-provenance/<digest>.json` entry with `Invalid coordination
backup path`. To restore with the older kit, use a separate copy of the
complete native backup, coordination sidecar and journal snapshot for the
same generation. In `backups/PROJECT.coordination.json` on that copy, remove
only the `.interface-ssh-provenance/<digest>.json` entries from `files`. If the
restore will use `backups/PROJECT.coordination.last-complete.json` on the copy,
make the same change there. Retain all other file entries and sidecar fields.
Use the sanitized copy for the older-kit restore. The preserved original
retains the signed evidence for a future new-kit restore.

### Interface attribution: one-way format, upgrade and rollback

`attribution` on `interface-entry-v1` is a **one-way format addition** once the
first host-operator `revise` is written in a program:

1. **Before the first host-operator `revise` write:** take a coordinated backup
   with `admin.py --root ROOT backup PROGRAM` and **copy that backup generation
   aside** while preserving file timestamps (`cp -a`, or via
   `admin.py --root ROOT backup-copy SAVED_DIR`). When copying manually, copy
   only the exact directory `backups/PROGRAM` and its exact dot-suffixed
   sidecars (whichever of `.coordination.json`,
   `.coordination.last-complete.json`, `.http-operations.sqlite3`,
   `.rooms.json`, `.rooms.last-complete.json`, `.interviews.json`,
   `.interviews.last-complete.json`, `.standards.json`,
   `.standards.last-complete.json`, and `.task-files` exist) — **never** use
   `backups/PROGRAM*`, which also matches any sibling project whose name starts
   with `PROGRAM` (for example `PROGRAM2`):
   ```sh
   mkdir -p "$SAVED_DIR"
   cp -a "$ROOT/backups/$PROGRAM" "$SAVED_DIR/"
   for suf in .coordination.json .coordination.last-complete.json \
              .http-operations.sqlite3 .rooms.json .rooms.last-complete.json \
              .interviews.json .interviews.last-complete.json \
              .standards.json .standards.last-complete.json .task-files; do
     [ -e "$ROOT/backups/$PROGRAM$suf" ] && cp -a "$ROOT/backups/$PROGRAM$suf" "$SAVED_DIR/"
   done
   ```
   Note that `backups/PROGRAM` holds only a single generation that every later
   `backup` or `backup --all` run overwrites (see the backup section above), so
   an uncopied pre-revise backup will be replaced by routine backups.
2. **What breaks on downgrade:** A pre-`kittrial-pscp` kit enforces a closed
   `ENTRY_FIELDS` set and fails closed on any anchor carrying `attribution`. It
   classifies that anchor as `malformed`, drops the key from `interface list`,
   and **refuses EVERY interface write in that program, including writes on
   unrelated interface keys** (`stored_owner`/`accept` fail closed whenever any
   anchor in the catalog is malformed).
3. **Rollback choices:** Once an attributed revision exists in a program, an
   operator has exactly two options:
   - **Option A (keep this kit):** Stay on this kit (or upgrade back to it).
   - **Option B (restore the preserved pre-revise backup into a new project,
     BEFORE downgrading the kit):** Perform the restore, link re-pointing,
     client cutover, and retirement of `PROGRAM` **before** downgrading the kit
     binaries (so `restore-new` runs against the same kit generation that wrote
     the sidecar and no live client or area points at the attributed `PROGRAM`
     database after downgrade):
     1. Pause routine backup timers and writes to `PROGRAM`. Because
        `restore-new PROGRAM NEW_PROJECT` always restores from
        `ROOT/backups/PROGRAM` — which by then holds a newer post-revise
        generation — move aside the post-revise `backups/PROGRAM` and its exact
        dot-suffixed sidecars (never `backups/PROGRAM*`, leaving sibling
        projects such as `PROGRAM2` and lock files untouched), then copy the
        saved pre-revise backup back into `ROOT/backups/` with `cp -a`
        (preserving file timestamps so `restore-new`'s `mtime_ns` manifest
        check matches cleanly):
        ```sh
        mkdir -p "$POST_REVISE_ASIDE"
        mv "$ROOT/backups/$PROGRAM" "$POST_REVISE_ASIDE/"
        for suf in .coordination.json .coordination.last-complete.json \
                   .http-operations.sqlite3 .rooms.json .rooms.last-complete.json \
                   .interviews.json .interviews.last-complete.json \
                   .standards.json .standards.last-complete.json .task-files; do
          [ -e "$ROOT/backups/$PROGRAM$suf" ] && mv "$ROOT/backups/$PROGRAM$suf" "$POST_REVISE_ASIDE/"
        done
        cp -a "$SAVED_DIR/$PROGRAM" "$ROOT/backups/"
        for suf in .coordination.json .coordination.last-complete.json \
                   .http-operations.sqlite3 .rooms.json .rooms.last-complete.json \
                   .interviews.json .interviews.last-complete.json \
                   .standards.json .standards.last-complete.json .task-files; do
          [ -e "$SAVED_DIR/$PROGRAM$suf" ] && cp -a "$SAVED_DIR/$PROGRAM$suf" "$ROOT/backups/"
        done
        ```
     2. Restore into a **new, unused project name** (`NEW_PROJECT`; a retired
        project name is never reused), verify `interface get` / `interface list`
        on `NEW_PROJECT` shows no attributed revision, and take a fresh backup
        of `NEW_PROJECT`:
        ```sh
        python3 admin.py --root "$ROOT" restore-new "$PROGRAM" "$NEW_PROJECT"
        python3 admin.py --root "$ROOT" backup "$NEW_PROJECT"
        ```
     3. Re-point every area's `program.member-of` link (`Program: NEW_PROJECT`)
        — for example via `client.py ... --project AREA --actor OPERATOR ref revise --file ...`
        followed by `admin.py --root "$ROOT" reference-apply AREA --actor OPERATOR --file ...`
        with `operation: "accept"` (or via the web UI) — verify or re-apply any
        `program.area.*` links added after the pre-revise backup, register
        `NEW_PROJECT` in the web service if used, and point clients at
        `NEW_PROJECT`.
     4. **Retire the old project `PROGRAM`:** `PROGRAM` remains intact with the
        attributed revision and its Dolt database is never deleted. Do **not**
        run `PROGRAM` and `NEW_PROJECT` as two live trackers. Retire `PROGRAM`
        so it is no longer served or backed up (`--force` is required because
        `PROGRAM` is a working tracker; archive it in the web UI as well if
        registered) and never reuse `PROGRAM`:
        ```sh
        python3 admin.py --root "$ROOT" retire-project \
          --actor "$OPERATOR" \
          --reason "Rolled back attributed interface revision into $NEW_PROJECT" \
          --force "$PROGRAM"
        ```
     5. **Only after** steps 1–4 succeed and `NEW_PROJECT` is live with
        `PROGRAM` retired, downgrade the kit binaries if needed.

     **Restoring that backup loses every coordination write — including every
     interface write — recorded in that program after that pre-revise backup.**
4. **Why `void-record` cannot roll back an attributed revision:** The current
   kit routes `interface-entry` and `interface-acceptance` comments to the
   interface kind so `admin.py void-record` can void malformed interface
   entries, but a well-formed attributed `interface-entry-v1` revision (and any
   live acceptance evidence) is protected and cannot be stripped with
   `void-record` to downgrade to a pre-`kittrial-pscp` kit.

Example host `revise` payload (followed by a separate `accept` naming the draft's
`revision` and `sha256` as `record_sha256`):

```json
{
  "schema_version": 1,
  "operation": "revise",
  "operation_id": "iface-quotes-rev2",
  "key": "iface.quotes.v1",
  "revision": 2,
  "expected_sha256": "<sha256-of-revision-1>",
  "name": "Quotes",
  "meaning": "Additive revision on behalf of area",
  "owner_project": "area",
  "owner": "person:maintainer",
  "schema": {
    "type": "repo-path",
    "path": "schema.json",
    "commit": "<40-hex-commit>",
    "anchor": null,
    "media_type": "application/schema+json",
    "sha256": "<64-hex-schema-sha256>"
  },
  "compatibility": {"rule": "additive-within-major", "change": "additive"},
  "replaces": null,
  "state": "accepted",
  "review_by": "2027-06-01",
  "tags": []
}
```

`--state` supplies current membership/accounts when program links were
accepted by web owners or when stored proposers have HTTP-shaped actor ids;
without it only operator-backed sides can be established.
An otherwise active owner-backed admission with no loaded current authority
view makes coverage incomplete and blocks retirement; it is not an inactive side.
An accepted side whose acceptor is no longer an enabled owner also makes coverage incomplete; only a side actually withdrawn or never accepted is outside scope. The program project itself is included in the consumer inventory.
The defining area is immutable for an existing entry, including its first and subsequent pending drafts. Revisions authorize against that stored area. Every acceptance and retirement, including receipt retries, rechecks all stored draft proposers against live operator allowlist membership or live defining-area roles, enabled accounts and, for agents, their current grant and its issuer. Web writes recheck the principal's own authority; a host actor label never grants
coordinator permission. The new delegation scope is `interfaces`, not an expansion
of an older reference/capability grant. Acceptance/retirement cannot fetch a URL or
run a schema. Compatibility remains unverified unless a current configured verifier
check proves the supported subset described in the compatibility hook section below.
Acceptance itself never computes or promotes a schema compatibility claim.

**One kit-wide lock order:** optional deployment semantic mutex
(`.interface-mutations.lock`), then a project coordination lock, then the live
authority/store lock, then journal/receipt locks and the native effect. Never take
an area/project lock while holding authority. Cross-project snapshots take one
project at a time and release it before the next; the final write locks only its
own project. Store-only account/member/agent and project registration mutations
use their authority transaction alone, and release it before invoking a canonical
backend. Host recovery/restore follows project-before-authority too. See
SYSTEM_DESIGN "Kit lock order"; there is no route-specific reverse order.

The semantic mutex covers only graph checks and effects: program-link reference
writes, interface writes, capability writes whose payload or stored declarations
touch interfaces (including v2-to-v1 withdrawal), native restores, and operator repairs or changes
that can affect this graph's evidence. Verifier-only configuration bypasses it;
host dispatch selects by command, never by an unrelated argument value. Decode/structural validation happens before
it. Unrelated reference proposals and v1 capabilities bypass it. Membership and
registration do not wait on it. Batches release it and the project lock between
items; mixed batches conservatively select against the batch. Its five-second
acquisition bound still returns 503 busy before an effect; relevant simultaneous
mutations can contend, but unrelated writes do not join that queue.

An interface write prepares authorized graph snapshots before its final project
and authority boundary. A snapshot acquires its project first and checks permission
under shared authority before export. The effect refreshes live roles/accounts/grants
under exclusive authority and gates even cached rows again. The frozen reader
cannot fetch another project there: a missing or newly readable area is incomplete,
never silently fetched or treated as empty. Drafts and non-retirement acceptance
need only the defining pair; accepting retirement inventories all possible consumers
within the area budget. The lock is not held across human review or a whole plan.
Direct edits, raw operator bd commands and other programs outside these entry
points bypass this discipline, just as they bypass the kit's project locks.

Retirement is a state-only draft followed by acceptance, not a successor-key
retirement. A capability successor-key retirement is a record acceptance decision: it requires a live accepted source revision (accept any pending draft first), the same party rule as acceptance, and for a web agent a named in-force record-acceptance delegation covering capabilities. The HTTP route requires the delegation decision and the canonical endpoint rechecks it under the write lock. A coordinator grant alone is insufficient. Host operator retirement retains its allowlist/F3 checks and exact replay; it can no longer retire a draft or inert acceptance. The request shape is unchanged; callers must pass the accepted revision/hash and agents must supply decision_id. The complete-view check runs **as the acceptor**, with no privileged
fallback and no decision override in slice 3a. An unreadable, absent, unsupported,
malformed or truncated area/catalog is not evidence of zero consumers. A single
coverage classifier applies to sides and capabilities. A well-formed capability with no retained approved interface declaration is outside the interface inventory, including v1 records and retired interface-free records; staff turnover on those records does not affect coverage. Historical declarations are checked comment by comment: an applied void repairs malformed comments, but voiding inert evidence cannot hide a formerly accepted consumer. A capability retirement honoured by the canonical reader is also outside scope even if it once declared interfaces; later staff turnover does not reactivate it. An inert or unauthorised retirement remains incomplete. A non-retirement withdrawal still needs live approval. For records in scope, an acceptance that exists
but is now inert for any reason (operator removed, role lost, account disabled or
grant no longer effective) makes coverage incomplete, even when the ordinary
catalog calls it draft-only. Only never-accepted records or an actual withdrawal whose approval is still live
are outside scope; an inert withdrawal needs current reaffirmation too. A known
consumer blocks regardless of the minor revision it pins. A later capability may
still declare consumption of a retired major; the register then reports
`consumes-retired`. The mutex prevents it racing the retirement check; it does not
silently rewrite that later declaration or claim the consumer vanished.

New-major acceptance and predecessor deprecation are two native entries. The
new-major F3/G1 check runs first. Deprecation changes only predecessor `state`,
with its own bound acceptance evidence, and preserves its schema/meaning/owner.
A pending predecessor draft blocks a new-major acceptance. A cut after the new
major commits can leave deprecation pending; the operation has not completed.
Exact retries reconcile the immutable plan and evidence before appending the
missing revision. Never infer cross-entry atomicity, release that operation or
allocate a new identity to get around it. If the original authorized actor cannot
retry, a configured operator completes it with
`interface-reconcile PROGRAM --operation-id ID --actor OPERATOR --reason TEXT
--disposition complete --state /path/to/existing-web-state.json`; its own new evidence re-attests the same state-only plan. Recovery confirms the exact live first-leg approval and immutable stored owner areas. It is an explicit fresh proposal of the planned state-only deprecation by the currently listed operator, with new bound operator evidence and a native reason audit; it does not re-accept the first leg or borrow its original proposer's lost rights. The defining area must still be linked in the current authority view. Ordinary retry remains refused after proposer demotion, but this explicit recovery can finish even if that proposer never returns. A program coordinator requests this configured-operator recovery; no new web reconciliation route is introduced. A host without the needed authority view cannot prove owner-backed links. The completed first-leg receipt remains intact and is not reconciled again.
Conflicting predecessor content/revision remains a refusal requiring inspection,
not an automatic overwrite. If a predecessor draft landed between the first commit and creation of the second-leg plan, inspect that draft with its owner. A configured operator can void that unaccepted draft with `void-record` (only after confirming it carries no live acceptance evidence), then retry the original new-major acceptance identity to create and finish the state-only plan. Never discard or overwrite the draft automatically. If the draft was accepted or changes cannot safely be voided, stop for operator/owner repair; both majors remain visible and the missing deprecation is not complete. `record-reconcile --kind interface` is the equivalent
operator entry point. Ordinary anchor release and void repair include interfaces;
a void cannot erase a revision that still carries live acceptance evidence.

Back up `.interface-requests/` **and** `.interface-transitions/` with the native
project directory. Both join the validated coordination sidecar and pending-
reservation inventory; transition bodies additionally validate the exact planned
record/evidence and identity/path binding. Backup/restore retains incomplete
plans instead of pretending only the first entry exists. Keep normal private
sidecar permissions. The deployment mutex file needs no restoration of ownership
state. No schema cache, interface verifier or runtime registry is introduced here.

### Offline interface compatibility checks

An interface's declared `compatibility.change: additive` is contributor data. A
trusted check compares the pinned schema bytes of two exact revisions; it does
not promote the declaration. The register exposes the derived result as
`compatibility` and `compatibility_evidence`. A supported break inside the same
interface major reads `breaking-without-version`; an incomplete proof reads
`compatibility-unverified`.

Merge the following fields into this installation's existing
`deployment.private.json` (the paths and identities below are examples):

```json
{
  "verifiers": ["schema-checker"],
  "interface_schema_repositories": {
    "billing-area": "/srv/schema-repositories/billing"
  },
  "interface_verifier_bindings": {
    "agent_0123456789abcdef": "schema-checker"
  }
}
```

The repository map is keyed by the interface's defining `owner_project`, not the
calling program. It names a configured absolute local repository path. A report
cannot choose that root. The verifier reads raw Git commit/tree/blob objects,
checks their hash chain and the schema's SHA-256, and reads only the pinned
relative path. It does not check out the tree, run schema extensions, filters or
hooks, fetch objects, or follow a schema reference or URL. Partial/promisor clones,
Git symlink/submodule entries, schema anchors/fragments and unavailable objects
are unverified. Existing checkout edits do not change a pinned object.

`operators` and `verifiers` remain native identity lists. An HTTP account/agent id
belongs in `interface_verifier_bindings`, whose value names an eligible native
verifier/operator. The authenticated service binds the actual HTTP author; the
host CLI cannot impersonate that id. An agent additionally needs its current
project grant, a live `interfaces` delegation, an enabled account/agent and the
normal proposer/party checks. A delegation does not lift independence policy or
allow an agent to verify a draft it wrote itself. An ambiguous party attribution
under independence policy remains unverified. Removing the binding or its native
issuer's authority invalidates the derived trust; transferring the binding to a
different issuer needs a new check.
The existing `verifiers remove` impact preview lists capability verification
changes only; it does not enumerate these interface checks. Removing an issuer
also makes checks through its interface bindings unverified unless that issuer
still has operator authority. Review interface compatibility after a revocation.
Local schema repositories and `interface_verifier_bindings` are installation
configuration, outside the coordination sidecar's operators/verifiers lists.
Retained native check records survive native backup, but a restored installation
must deliberately configure its source roots and HTTP bindings before they can
establish trust; restoring a record alone grants no authority.

The check request contains exactly these fields:

| Field | Value |
| --- | --- |
| `operation_id` | Stable identity for this attempt; use a new one for a new check |
| `key` | One `iface.<name>.v<major>` key |
| `old_revision`, `old_record_sha256` | The preceding reader-approved revision and its exact interface record hash |
| `new_revision`, `new_record_sha256` | The current accepted record or current draft, and its exact interface record hash |
| `direction` | `request` or `response` |
| `decision_id` | The agent's delegation decision, otherwise `null` |

The record hashes differ from the schema byte hashes in the schema pointers.
A caller cannot skip an intervening approved revision to choose a more favourable
baseline. A check of a draft is bound to that draft's hash; accepting it creates a
new revision/hash and needs a new check. Public compatibility describes the
accepted record when one exists. Neither a reported pass nor a check of another
revision clears its drift.

A native verifier/operator runs:

```sh
python3 admin.py --root ROOT interface-verify PROGRAM --actor schema-checker --file check.json
```

The host hook computes its result from the configured repository. It accepts no
caller-supplied trusted classification. For an ordinary reported claim use
`interface-report` with the same request and `--claimed additive|breaking|unknown`;
that route always records untrusted data.

The authenticated HTTP equivalents are
`POST /v1/projects/PROGRAM/interfaces/KEY/verify` and `/report`. The route supplies
`key` and the operation identity from the normal Idempotency-Key; submit the other
request fields. `/report` additionally accepts `claimed`. `/verify` needs current
coordination authority plus the configured verifier binding; an agent names its
delegation in `decision_id`. `/report` needs ordinary record-writing membership
and cannot grant trust. Neither route accepts actor, repository, result, proof or
trusted-status overrides.

An exact retry returns its existing immutable check record without a native
write. Both HTTP replay caches run a read-only native evidence/current-caller-authority
check first. Missing or voided evidence, stale revision hashes or an obsolete
algorithm refuses the old success. Trusted checks additionally recheck source
configuration, the exact verifier binding, and current verifier/delegation/party
authority. Reports grant no verifier authority and remain untrusted. The read-only
guard does not repair evidence. Use a new operation identity for
a new authorized assessment; a lost delegation restriction is repaired by a fresh
owner decision, as in the delegation recovery section. Existing damaged decisions
stay inert.

A trusted route can still report `unknown`: missing source objects/configuration
or an unsupported schema never becomes additive. Configure a usable pinned local
repository and retry with a new operation identity. URL pointers require a normal
reviewed revision to a supported repo-path pointer before this hook can prove
them. Reads inspect retained evidence and current authority/configuration; they
do not fetch schemas or continuously reread Git object contents. Evidence binds
algorithm version, both interface revision hashes, both schema digests/source
commits, source proof and verifier binding. A changed pin/version/binding remains
unverified until rechecked. Raw record `trusted` marks the producer route; the
derived compatibility block is the current trust decision.

#### Supported comparison subset

For standalone `application/schema+json`, both roots explicitly name JSON Schema
draft 2020-12. Supported assertions are one simple `type`, object
`properties`/`required`/boolean `additionalProperties`, `enum` or `const`, homogeneous
array `items`, numeric minimum/maximum and exclusive bounds, and string/array
minimum/maximum lengths. Metadata is limited to `$schema`, title, description and
`$comment`. Numeric comparisons accept JSON integers and finite binary-exact
fractions such as `0.5`. An inexact decimal such as `0.1`, or a lexeme whose float
conversion would change its value or turn it into an integer, is unknown.

Request comparison proves that NEW accepts every value OLD accepted. Response
comparison proves that OLD accepts every value NEW may return. An unqualified
standalone JSON Schema additive flag requires both directions. A single directional
proof remains visible as scoped evidence while the overall flag stays unverified.
A break requires a checked bounded counterexample; failure to prove containment
alone is unknown. Reasons include the direction and, for value counterexamples,
a SHA-256 of the deterministic checked witness.

For OpenAPI 3.1.0/3.1.1 JSON (`application/vnd.oai.openapi+json` or
`application/vnd.oai.openapi`), the subset is static ASCII paths (letters, digits, slash, underscore, dot and hyphen), explicit HTTP methods,
inline application/json request and response schemas from the subset above, and
explicit numeric response status codes. Each operation is checked in both request
and response directions. Added operations are supported; removed operations,
new response statuses and newly required bodies are breaking where the supported
contract proves that result. Parameters, templated paths, components, security,
servers, headers, links, callbacks and other operation contexts are unknown.
Duplicate operation IDs and changed SDK operation identifiers are also unknown.
HEAD/TRACE, bodies on methods other than POST/PUT/PATCH, interim/no-body
response statuses, repeated slashes and dot path segments remain unknown; this
subset does not infer ambiguous HTTP body or path normalization semantics.
Removing an explicit response status, including a non-2xx status, is breaking
when the old request is reachable and a bounded witness satisfies that exact old
response schema.
Structural removals/new statuses need a bounded reachable value witness; an empty
or unproved domain never invents a break.

All `$ref`/`$dynamicRef` constructs, including local references, YAML, unknown
assertions, unions/composition, mismatched dialects, duplicate JSON keys and
ambiguous or invalid constructs remain unverified, even when otherwise unchanged.
The whole pair is validated before a positive inference. Limits are 1 MiB per
schema, 32 JSON nesting levels, 10,000 JSON nodes, 1,000 combined paths/operations
and 10,000 comparison steps. Source proof additionally bounds path depth, object
bytes/total bytes and elapsed Git-read time. Evidence text is bounded. Exhaustion
is unknown, not an additive inference.

The hook writes evidence and flags. Existing acceptance, retirement and program
coverage rules continue to govern lifecycle changes.

## Review standards sidecar, `serving_repos`, and host trust boundary

- **Deployment git object store (`serving_repos`):** In `deployment.private.json`, configure optional `"serving_repos": {"<pid>": "/abs/path/to/repo.git"}` (and optional `"serving_target_ref": {"<pid>": "refs/heads/main"}`) so R4 path/language applicability computes `git merge-base <target_ref_sha> <commit>` against `<commit>` without relying on author-supplied `base_commit`. Bundle deliveries validate `file:line` citations in a temporary bare repo serialized one-at-a-time via `<root>/.standards-bundle-fetch.lock` (and in-process semaphore) outside `<project>/.coordination.lock`, capped at `delivery_serve_max_bytes` with `protocol.allow=never` / `protocol.file.allow=always` and a 60-second git timeout.
- **Sidecar backup and restore (`backups/<pid>.standards.json`):** `admin.py backup` writes `<project>/.standards/` into `backups/<pid>.standards.json` (keeping `.coordination.json`'s frozen path allowlist rollback-compatible), and `admin.py restore-new` restores it unless `--without-standards` is supplied.
- **Host operator trust boundary:** `admin.py standards ...` (`put`, `rule-edit`, `draft-decide`, `set-gate`, `record-commit`, `waive`, `owner-departed`) trusts the host shell and checks `--actor` against configured operators. Agent worker lanes must never run as the kit user on the coordination host; connect agents only via the confined SSH `endpoint.py` or HTTP credentials.

## Waiting list unreadable-task handling (`waits-unreadable`)

- **Shared fail-visible reporting across `work lanes` and `waiting` (kittrial-5bb.613, reconciled in kittrial-5bb.644):** When a single task holds a comment with an unparseable `created_at` or a missing comment `id`, neither `work lanes` nor `waiting` / `waiting --metrics` fails the whole project read. Both surfaces use the same flag (`waits-unreadable`) and sanitized reason (`<task> comment <cid>: created_at is not ISO-8601` or `<task>: waits could not be read`, one printable line <=240 chars, never emitting the raw malformed timestamp; `waits.unreadable_wait_reason`). The lanes board keeps the row on its declared state, flagged. `waiting` lists the row (kittrial-5bb.644): it is recomputed tolerantly and its wait or silent-lane record carries `warnings: ["waits-unreadable"]` with the reason; the read reports the task in the additive top-level `unreadable_tasks` list (`unreadable_tasks_count`, each entry carrying `task`, `lane`, `actor`, and `reason`), and a wait whose start does not parse is served under `stale` with `timestamp_unparseable` true. Only a task that cannot be read even tolerantly is dropped - excluded from `items`, `total`, `silent`, and metrics buckets - and then reported in the additive top-level `unreadable` list (`unreadable_count`, each entry carrying `task`, `title`, `status`, `lane`, `actor`, `flags`, and `waits_unreadable_reason`). For both lists, `waiting` excludes closed tasks while `waiting --metrics` includes closed tasks because daily metrics span closed episodes; `own` scope sees only its own tasks (not broken tasks held by another lane), `--on-me` surfaces them to coordinators, the lane's owner, and the holder, `--all`/`--metrics` show all in scope, and `--role coordinator` shows them while other roles return `[]`. A delivered contribution whose review record carries a blank native stamp keeps a fail-visible wait flagged `review_history_damaged` (kittrial-5bb.644); operator reconciliation (`admin.py void-record`) is the remedy.

## Native `bd` environment and `git >= 2.31` (`beads.role`)

`native.bd_env` sets `beads.role=maintainer` via `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_*` / `GIT_CONFIG_VALUE_*` narrowly on `bd` subprocesses (leaving `admin.environment` untouched) to suppress the beads 1.2.2 `beads.role` stderr warning. Because `git` ignores `GIT_CONFIG_COUNT` prior to `git 2.31`, `native.bd_env` runs a cached `git --version` probe once per resolved `git` path per process (2 s timeout on Linux; on Windows a wrapper spawning a grandchild holding pipes can outlast the timeout; never run on early-return paths where `GIT_CONFIG_COUNT` is malformed/negative or `beads.role` is already set) and writes one warning line to process `sys.stderr` if the resolved `git` banner reports `< 2.31` (silently ignored if `sys.stderr` is `None` or closed). The warning is never placed into a structured reply's `stderr` field: operators see it directly on `admin.py` and in the HTTP service journal, whereas on the SSH endpoint `client.py` drops raw endpoint process stderr on success and shows its first 1,000 characters on failure. On hosts with `git < 2.31`, upgrade `git` to `>= 2.31` or set `git config --global beads.role maintainer` for the runtime's `HOME`. Missing `git`, timeouts, or unparseable version output cache `unknown` and stay silent so `bd` is never stalled or failed.

