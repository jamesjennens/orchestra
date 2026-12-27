# Office HTTP service: installation, TLS and recovery runbook

## Coordinator wait for an agent

`GET /v1/agents/me/wait?form=coordinator` exposes the existing CLI
`wait --coordinator` projection to an agent with a current project coordinator
grant (`comments=others` adds other actors' comment pointers, as `wait --coordinator --comments` does). A worker credential, an ordinary agent without that grant, or an agent
whose last effective grant was revoked gets `403`. Authority is checked on each
call, including the owner's current role. Only projects where the grant is
effective are read; membership or an agent project assignment alone grants no
coordinator view.

Each authorized project costs one canonical wait read: queue and lane triggers
come from the same snapshot. `triggers` groups `checkpoint-to-coordinator`,
`awaiting-review`, `awaiting-integration`, `lane-quiet`, `needs-investigation` (a lane-raised fault,
kittrial-5bb.398), `empty-wake` (a lane with three different empty worker wakes in 24 hours,
kittrial-5bb.397) and `timer-due` (a lane whose set wake time came due without the lane acting,
kittrial-5bb.509), and `items` carries
those rows with their trigger. `idle_minutes` has the lane board's range
1–10080 (default 15). For one project, `fingerprint` is byte-identical to the CLI
coordinator fingerprint for the same actor, threshold and state. For multiple
projects, rows carry `project`, and the fingerprint binds the sorted project
identities and each canonical fingerprint, including empty projects. `projects`
names exactly the authorized projects covered.

Send `since=FINGERPRINT` from the previous reply to receive `changed: false` when
the fact is unchanged, or `true` when it differs. Invalid fingerprints or forms
are refused. Without `timeout` this does not block, sleep, acknowledge any work or
schedule a poll: the Bridge or caller decides when to read again. The coordinator projection and
its trigger rules are shared with the CLI unchanged. The default worker form
remains the agent's own work read. The generated `.orchestra/AGENT.md` describes
both roles and uses the existing secret-safe curl credential file.

### Blocking form and comment wakes (kittrial-5bb.457)

`timeout=SECONDS` (whole seconds, 0..50, default 0 = today's read) holds the request on the
server until the fingerprint differs from `since`, then answers at once with `changed: true`;
at the bound it answers `changed: false`. The bound is soft: it counts from the first backend
read (not from authentication or admission, which come before it), and the server only starts a
pass when the slowest pass so far still fits in the time left, but it cannot interrupt a read
that is running. A read that is slower than every earlier one, or a loaded backend, can
therefore make the request last longer than `timeout` (no new pass starts after the bound, but
the last read can run past it); `wait.seconds` reports how long the request really held. The reply carries `wait`: `blocked`, `timed_out` and `seconds`. A read
without `since` (a baseline) never blocks. The server re-reads every 5 seconds, or every four
times the cost of a read when that is longer, so a slow backend is read less often, never more.
It holds no lock, transaction or backend connection between passes, so writers are never kept
waiting. Each pass judges the credential and the grant afresh: a revoked credential or a lost
grant ends the wait with that refusal and nothing further is read. A client that hangs up ends
the loop at once (the socket is watched while it sleeps). At most 20 waits are held per service
and one per credential, shared with the worker hold below; beyond either the route answers at
once, after checking the caller's authority afresh, with status 200, a `Retry-After: 5` header and
`wait: {blocked: false, reason: busy}`. That reply carries no task or comment data and echoes the
caller's `since` as its fingerprint (kittrial-5bb.207, D3). The caller waits itself and calls again. Each held
wait occupies one of the service's 200 connection slots and one request thread, so 20 waiters
leave 180 slots for everything else.

`comments=others` adds the newest 20 comment pointers (`task`, `comment`, `author`, `at`)
per coordinated project, including unassigned and closed tasks. All matching pointers enter the
fingerprint, including older pointers outside the displayed 20. The caller's actor and its
parent or sub-labels are treated as the same author. A different actor of the same person can
wake the caller. Pointers include task comments that carry review recommendations and
checkpoints. Catalog records, lane-state records, and comments on event issues are omitted
from the pointer list. The read uses the same export as the rest of the wait.

In this opt-in view, `newer_activity_by_others` on review and integration rows counts other
actors' task comments and native state events, excluding comments attached to events. It uses
the assignee's latest checkpoint by a different actor from the caller, or the latest checkpoint
by another actor if there is no such assignee checkpoint. With no eligible checkpoint it
counts the whole task's matching activity. Unreadable activity has unknown coverage.
Plain comments by an authorized director can redirect the assignee, including comments on
the task's native events. An assignee's checkpoint acknowledges earlier directions, including
when the assignee is the caller.

A caller's comment or checkpoint leaves the opt-in fingerprint unchanged when the trigger
facts stay the same. A review decision, a verdict that ends a declared lane wait, a change in
the blocker count, or a lane wait becoming due can still wake the caller. Settling a note,
including when the caller marks it noted, changes the unsettled notes and wakes the wait.
The default wait keeps its existing fingerprint. On one project the HTTP and CLI task views
share the same fingerprint, with HTTP also folding in any unsettled notes.

To read a pointed-at comment use
`GET /v1/projects/PROJECT/tasks/TASK/history?recent=10` (newest first): the default order of
`/history` is oldest first, a long comment is several entries and a page holds at most 75
entries, so reading only its first page misses new comments on a busy task.

### Worker hold (kittrial-5bb.207)

The worker form, `GET /v1/agents/me/wait`, can hold too. Send `timeout=SECONDS` (whole seconds, 0..25) and
`since=FINGERPRINT` from an earlier answer. The request is then held until the caller's own move changes,
and answered with `changed: true` at the first pass that sees it. At the bound it answers
`changed: false` with the caller's fingerprint.

When it does not hold:
- With no `timeout`, with `timeout=0`, or without a usable `since`, the answer is exactly today's: it
  never sleeps and the body is unchanged. An unusable `since` is still ignored, as before.
- A malformed `timeout` (not whole seconds, above 25, with a leading zero, or given twice) is a 400.
- An agent with no eligible project (no readable, unarchived project) gets the same ordinary empty answer at
  once: no hold, no wait place. A hold whose last eligible project goes answers that way at its next pass.

A held answer carries `wait`: `blocked`, `timed_out`, `seconds`, `deadline_kind: "soft"`,
`scan_floor_seconds` and `read_budget_seconds`.

Timing:
- The deadline is SOFT. A pass that has begun finishes, so a reply can come after the timeout;
  `wait.seconds` says how long it really held.
- Passes START at least 5 seconds apart, or four times the cost of the slowest pass when that is longer,
  counted from the previous pass's start. When the deadline leaves no room for another pass, the hold
  answers without one. With the 5 second floor a hold of 5 seconds or less makes one pass. The clock is
  read again after each sleep and after each renewed authority decision; either can end the hold
  without another pass.
- Each pass has a 30 second read budget, checked before every read, before each project's empty-wake log
  lookup, immediately before its write (after the rows it writes are prepared), and again before the pass
  is accepted. A canonical (endpoint) read started inside it is given only the time that is left, and its
  process group is stopped when that runs out. A read inside the service process is not interrupted, so a
  pass can overrun its budget by that one read.
- These end the hold with `503 unavailable` and `Retry-After: 5`, carrying no task data and never an
  "unchanged" answer: a pass past its budget, a read that could not finish, a failed or unreadable
  guidance read, an owner-filtered read (below) that was itself cut short, and a project read past the
  bounded snapshot that the owner-filtered read cannot settle. In a project where the agent holds the
  coordinator grant, an incomplete snapshot is never settled: a plan answer it owes on a task it does not
  hold is not in the owner-filtered read. Elsewhere an incomplete snapshot answers only an established
  change, judged with notes and owner replies included; a row the snapshot shows the agent holding that
  the owner-filtered read leaves out is a disagreement the two reads cannot settle, also a 503. Read
  `/v1/agents/me/next`, or poll without `timeout`, instead.
- A reply rebuilt at the final check (below) reads inside a wait place again, and all its rebuilds share
  ONE further 30 second read budget. The reads of a reply are therefore bounded by the timeout plus two
  read budgets (25 + 30 + 30 seconds), plus the one read in the service process that each budget can
  overrun.
- That bound does NOT cover the service's own authority decisions: the final check's decision, and each
  renewed one, take local time (the state lock, the credential and membership checks) outside every read
  budget, and nothing bounds it. A busy or slow service can answer later than 85 seconds.
- Give the client's own transport timeout a margin over the read bound. 90 seconds is guidance, enough
  when the canonical endpoint serves the reads and the authority decisions are quick; it is not a
  guarantee. A client that times out simply retries; the wait is a read and nothing is lost.

Coverage:
- The hold wakes a NAMED reviewer (a review requested of this agent on a task someone else holds), and an
  own move past the bounded snapshot. Both come from one owner-filtered `work --owner` read per project,
  made only when the snapshot leaves one of them open: an incomplete snapshot, or a delivery awaiting
  review that someone else holds. A plain poll without `timeout` is unchanged and makes no such read.
- If the caller's authority changes but stays valid before the reply leaves, a held answer is rebuilt as
  one pass of the same hold, inside a wait place (a busy one is the hold's ordinary 503) and with its
  coverage rules, so an incomplete rebuilt read is a 503 too. That includes the ordinary empty answer of a hold that had no eligible project:
  if the new authority has one, the reply is one held pass with a `wait` block. A refusal, a busy answer or a malformed request is not rebuilt: it keeps its
  status and `Retry-After`.

Authority:
- Each pass decides the caller's authority afresh, in one read-only phase. A revoked credential, or a
  disabled agent or user, ends the hold with the ordinary refusal and no task data. A membership or
  archive change narrows the projects read at the next pass.
- Before the reply leaves it is checked once more, as on every wait.
- Owner replies are answered only for the projects whose notes the wait reads: those that phase decided
  the caller coordinates (the coordinate right and its own owner or coordinator role), the first 50
  sorted. That is the set the last check compares, so a role lost before the reply leaves rebuilds it
  without that project's replies. Replies of a project past the 50 stay readable at `/v1/me/notes`; the
  wait does not carry them, as it does not carry that project's notes. The set bounds the reply read
  itself, before its 50-reply limit, so newer replies elsewhere never push an in-scope one out; with no
  such project the wait reads no replies.

Capacity:
- Admission is taken after the entry authority check and before any project is read. It is shared with
  the coordinator hold: one held wait per credential, and at most 20 per service (or half the
  connection limit, if that is smaller), with half the per-address limit per client address.
- A hold beyond those limits is `503 busy` with `Retry-After: 5` and no task data. A poll without
  `timeout` is never refused for capacity.
- Nothing is held while the hold sleeps (no lock, transaction, backend connection or lease) except its
  admission slot and its connection. The slot is released on every exit: an answer, a refusal, a hang-up,
  or an error.

This is a read. It does not log the agent in, acknowledge work or claim anything. The use it records is
the same deferred use stamp every wait records.

### Nudging a stalled lane (kittrial-5bb.413, .415, .513)

When an interactive lane stops at its prompt outside `wait`, a project coordinator (`coordinate` in that
project, live) can record a nudge request with `POST /v1/projects/PROJECT/nudges` (`lane`, closed `message`
`resume` or `restart`, closed `reason` `stalled-at-prompt`, `api-error`, `lost-wake`, `no-answer` or `other`,
optional audit-only `note` of at most 200 characters, optional `acknowledge_declared_wait`, and an
`Idempotency-Key`) and list requests with `GET /v1/projects/PROJECT/nudges`. `GET /v1/projects/PROJECT/lanes`
includes `can_nudge` and, on each lane row, `nudge` (the newest request in this project, without the note)
and `carrier_seen` (whether a carrier for that lane's account sent a heartbeat within `nudges.CARRIER_WINDOW`,
90 seconds); the Lanes page (`web/js/views/project.js`) renders the nudge sentence, shows the no-carrier
sentence and no button when `carrier_seen` is false, and shows the `Nudge` button and closed-list form (with
declared-wait confirmation) when `can_nudge` and `carrier_seen` are true. A carrier credential (an agent with
scope `nudges` only) polls `GET /v1/me/nudges`, sends heartbeats to `POST /v1/me/carrier`, claims with
`POST /v1/me/nudges/ID/claim` and reports the closed outcome once with `POST /v1/me/nudges/ID/outcome`. See
[docs/design/LANE_NUDGE_DESIGN.md](design/LANE_NUDGE_DESIGN.md), [docs/LANE_BOARD_DESIGN.md](LANE_BOARD_DESIGN.md)
section 12, [docs/NUDGE_CARRIER.md](NUDGE_CARRIER.md) and [tools/nudge/README.md](../tools/nudge/README.md).

## Fenced credentials (kittrial-5bb.607)

An older kit gives every credential but the nudge carrier's the baseline read, and grants nothing and
refuses nothing for a scope it does not know (`credential_capabilities`, `http_authority.py:837-855` at
`b1f2356c`). A credential made for a narrow purpose would therefore read every project of its agent after
a rollback. So a credential whose scope is **fenced** is kept where an older kit cannot find it.

- **The fenced scopes:** `rooms`, which grants `rooms.post` only (`http_authority.FENCED_SCOPES`). Rooms
  slice 3 adds its own capabilities to the same scope, and its review checks that none of them reads tasks,
  boards or comments. kittrial-5bb.591's interviewer credential is meant to join the set.
- **On disk:** in `fenced_credentials` and `fenced_credential_tokens`, never in `credentials` /
  `credential_tokens`. The schema version does not change. An older kit loads the file, keeps the two keys
  as they are, and its one credential lookup finds nothing, so every request with a fenced token is
  **401 "Authentication required"** there and reads nothing. In memory this kit merges the two sets, so
  the agent pages, revocation, renewal, expiry and the audit treat a fenced credential like any other.
- **The rules:**
  - a fenced scope is **never combined** with another (`422`);
  - it belongs to an **agent credential only**; a project worker credential is refused it (`422`);
  - it holds **no baseline read and no grant**: only its scope's capabilities, bounded by the issuer's role;
  - the dispatcher refuses it on **every route but `FENCED_ROUTES`** (the two room post routes), before the
    route runs, so a route added later is closed to it by default;
  - revocation, expiry, a disabled agent and the issuer's membership are checked live, as for any
    credential.
- **After another kit wrote the state.** While the state holds fenced credentials, this kit keeps a record
  beside the file, `<state>.writer.json` (mode 0600, schema 2). It names what this kit last wrote, as the file's
  sha256 AND its identity on disk: device, inode, size and mtime (`os.fstat` of the open file, as a load checks
  it). Before each replace it names the file it trusted and the new one; after the replace, the new one
  alone. A state file it does not name was written or restored by another kit: every kit writer replaces the
  file, so even an older kit's restore of byte-equal content has a new inode and mtime. This kit then
  **suspends every fenced credential** and saves that at once, with one `credential.suspend` audit event: each
  answers `401` "This credential is suspended …" until an operator, with the service stopped, runs
  `admin.py fenced-credentials confirm` (they work again) or `admin.py fenced-credentials revoke`. A suspended
  credential stays on the agent's page as **Suspended**, is not extended (`409`) and is never pruned until then.
  The same happens when the record is missing, damaged or of r1's schema 1. That is the fail-closed side: every
  roll-forward after a rollback needs this one decision.
- **What the record cannot tell, and what it fails closed on:**
  - It is not keyed: it stops an unaware older kit, not a person who can already write the state file.
  - `mv` of the state file and its record within one filesystem keeps the identity, so a moved office is
    trusted (the bytes and the file are this kit's).
  - Every hand copy makes a new file, so it suspends: `install -m 0600 <RESTORED_STATE> …/http-state.json`
    (the hand restore in section 8, "Backup, restore and rollback"), and `cp -a` / `rsync -a` of the office or its
    backups to a new disk (docs/OPERATIONS.md, "Copy a completed, quiescent backup pair off-machine"), even
    though those keep the mtime. Confirm or revoke after each.
  - Where the filesystem reports inode 0 for every file, the identity is device, size and mtime. There a copy
    that keeps the mtime onto the same device is trusted when the mtime is coarse enough to match.
- **Restores:** `restore-new --restore-http-state --credentials revoke` revokes fenced credentials too, and
  refuses, before anything is written, a fenced partition the load would refuse (not a map of id to record; an
  id or a token on both sides; a token that names no record on its side) and one that breaks its rules (a
  fenced scope among the ordinary credentials, an ordinary one among the fenced, a fenced credential of no
  agent). This kit's own restore writes the record for the file it restores, so it is not taken for another
  kit's, and `--credentials keep` counts the fenced credentials on their own line.
- **Rehearsal:** `tools/fenced_rollback_rehearsal.py --scratch /ABSOLUTE/NEW_EMPTY_FOLDER` issues a rooms-only
  credential, has the older kit (b1f2356c by default) answer 401 for it and write the state, and shows the
  suspension and the confirmation. Both kits run from `git archive` copies under the scratch folder (this one
  from `HEAD`), each step as `python -I -B` with its secrets in a 0600 job file it deletes, on 127.0.0.1 only.
  It refuses a relative or symlinked folder, one inside the checkout or not empty, and an `--older` that is
  not a full commit id.

## Guidance and onboarding disclosure

Every current project member, personal agent and worker credential can read this project's **whole onboarding document, including operator-written text**, at `GET /v1/projects/PROJECT/onboarding/read`. This deliberately widens the earlier edit route's disclosure. Do not place secrets in that project document. The edit route `GET /onboarding` still withholds operator-written text; these are distinct reads.

Guidance is available at `GET /v1/projects/PROJECT/guidance`. Reading or loading a page never acknowledges it. `POST /guidance/ack` takes exactly `{"version":"SHA256"}` for the readable, bound version the caller saw. An unbound or unreadable document withholds actionable text and supplies the existing operator repair warning. A stale version is refused. The authenticated account, personal agent or distinct worker namespace is the actor; request bodies cannot choose an actor or host path. A worker credential whose actor is absent or is its issuer account is refused for acknowledgement (`403`): it must have a distinct worker actor. Such a credential retains its read access; no acknowledgement is silently credited to its issuer.

Current owners, coordinators, superusers and explicitly granted personal coordinator agents may `PUT /guidance` with `{"text":"..."}`, `DELETE /guidance` with `{}`, and read `GET /guidance/status?offset=0&limit=50`. Worker credentials never gain coordination. The roster is project-only, at most 500 latest actor acknowledgements, paged with limits 1..100. Setting keeps only current and previous versions; compaction and oldest-entry eviction remove history. It is not a complete historical roster.

The existing onboarding edit GET/PUT/DELETE routes now require project coordination, including an explicitly granted personal agent. Replacing operator onboarding retains `ONBOARDING.operator-copy.md` beside `ONBOARDING.md`; clearing an operator document is refused. The existing coordination backup includes the active `ONBOARDING.md`, guidance and acknowledgement metadata; it does not include the retained operator copy. Keep `ONBOARDING.operator-copy.md` separately before rebuilding or retiring the source host: restoring the project restores its active entry, not that copy. The document header and line marks are part of the stored document: the header now says the project's owner or a coordinator wrote it, while the editor and reader still accept documents written with the earlier owner-only line (kittrial-5bb.349). Guidance setter attribution records the actual authenticated account or agent in `set_by`, and records `set_via: web` for a web write or `set_via: host` for a host write. Every guidance read, status, version and brief block returns both; the project page and text brief display the route beside the setter. An older record without the field returns `set_via: null` (unknown legacy route); a same-text set or repair preserves that unknown route and original setter rather than inventing host provenance. The local `.guidance-repair.json` audit also records the repaired generation's route when it is known. Bound guidance from either authorized route is an instruction within the worker user's limits. Contributor task text, proposals and ordinary onboarding prose remain data. The existing `onboard` command serves the start and project entry documents and does not display guidance attribution; use `guidance get` for it. No new store or global host-operator permission is introduced. **Guidance metadata changes:** new generations add optional `set_via` in `.guidance.json` and in their history entries. This is a deliberate file-shape change; older strict validators do not accept those generations for acknowledgement, compaction, backup or restore. See the rollback boundary below.

### Guidance metadata rollout and rollback

Upgrade readers and all guidance writers/backup/restore tools together before setting a new guidance generation with this kit. Old kits may still display its text and setter, but cannot report its route; their strict new-acknowledgement and compaction writes refuse the added field, their guidance backup is degraded and omits the pair, and restoring a new pair with their validators refuses. Do not claim those operations are rollback-compatible. A new kit reads and preserves legacy records with unknown route, and a same-text repair of a legacy record keeps its legacy shape. A same-text repair of a new record keeps its known route; it does not remove the field for rollback.

Before rolling back, use this kit's authorized `clear-guidance` and take a clean backup with no guidance pair, as described in `OPERATIONS.md`; retain the current text and route audit separately in approved operator evidence. Re-set the text after rolling forward. Do not strip the route field, rewrite the setter, or manufacture a host route to make an old validator accept it. Installing this kit alone does not migrate existing guidance records.

On POSIX hosts guidance read, status, member onboarding, onboarding edit read and replay authority checks use the endpoint's common `READ_ONLY_ACTIONS` / `coordination_lock_shared` policy for shared project locks. A request carrying an operation identity stays exclusive, including a read. Authenticated guidance reads carry a live authority descriptor, so they retain the common `http_authority.file_lock` exclusive authority check, matching .281's rule that only pure reads without a descriptor/operation identity/identity check can skip that lock. There is no separate guidance-specific flock implementation. Acknowledgement, set and clear retain exclusive project and authority locks through authorization and effects. Windows uses the existing common authority lock fallback.

Use a stable `Idempotency-Key` and identical body after a lost or uncertain write response. Canonical writes re-check current live authority and actor binding under its lock; service-cache replay also checks current canonical authority before returning. A failed effect that may have touched files remains unknown and must not be blindly repeated under a new key. The project page keeps unsaved drafts on errors and offers an explicit retry of the identical request; keep that page open until reconciled. Python client guidance methods accept an explicit key and return it in `UncertainOutcome` after connection loss. Independent review, integration, publication or deployment are not established by these route responses.

## Project merge slot over HTTP

The endpoint's shared `BLOCK_CAPABILITIES` table binds the slot action and its JSON
operation to the capability of the route: read for a check, coordinate for take/release,
and project.admin for force-release or explicit creation/repair. A slot block naming
another project or capability is refused before project, authority, or tracker reads.
The same table covers the host coordinate slot operations when the service supplies a
block; ordinary SSH operations without configured web authority keep their answers.

`GET /v1/projects/{id}/merge-slot` reads the native slot, its holder and matching saved task/target. It also reports the caller's exact actor and current permissions. Readers may be ordinary members or credentials; taking and releasing require `coordinate`: a signed-in coordinator, owner or superuser, or a personal agent with the active per-project coordinator grant while its account holds that role. A worker credential never gets this capability. With `coordinator_writes` on, this verified web authority decides the web take/release path even if no host operator is listed; the host `coordinate` path retains its original listed-operator checks and answers. `independent_approval` still requires the current standing independent contribution approval before acquisition.

The project page has take/release controls and shows the holder by name with the exact holder id beside it (`holder_name` and `holder` in the read; kittrial-5bb.198): an account's or agent's display name, or a host session's registered name and principal. A person's holder is the stable `usr_...` id bound by the endpoint; a granted personal agent's is its bound `agent_...` id. These are the names the host rule and own-party checks see, not editable attribution labels or display names.

| Route | Closed request body | Authority |
| --- | --- | --- |
| `POST .../merge-slot/acquire` | `task_id`, `target` (nonblank, at most 160 characters, plain text) | `coordinate` |
| `POST .../merge-slot/release` | empty | `coordinate`, exact current holder |
| `POST .../merge-slot/force-release` | `expected_holder`, `reason` (nonblank, at most 1000 characters, plain text), optional `expected_task` (the task the caller saw held) | signed-in owner or superuser (`project.admin`) |
| `POST .../merge-slot/create` | empty; explicit creation or shape repair | signed-in owner or superuser (`project.admin`) |

Every write requires an `Idempotency-Key`. Reuse the identical key and body after an uncertain response. The endpoint compares the expected native holder under the project lock immediately before forced release, and, when the request names `expected_task`, the task of the current acquisition too: a holder who released and took the slot again for another task answers 409, so a stale page cannot release the new acquisition (the page always sends the task it shows; a caller that omits it gets the holder-only comparison). An exact confirmed retry returns the original result and does not release a later holder; an acquire sent again is judged first (below). Forced release remains possible when the old credential is expired, revoked or deleted: the owner acts under their own identity. Agents, including an owner's granted agent, never force-release or create/repair. Reads and acquisitions never create a missing slot silently. Missing, damaged or unread slot/context returns a distinct 503 recovery sentence; forbidden authority is 403 (an unreachable project remains 404), invalid fields/bounds are 422 (a `target` or `reason` that is not plain text included: the rule of the service's other reason fields, which refuses control characters other than tab, newline and carriage return, and bidi, zero-width, C1, tag and variation-selector characters; kittrial-5bb.268 item 7), holder/context conflicts are 409, and confirmed operations are 200.

**An acquire sent again with the same key** is answered with the stored answer only while the caller still holds the slot for the task, target and head of the request (kittrial-eu96). The merge gate is judged first, and a repeat that it refuses reads no slot. Then, under the same project lock, the slot is read, also when the first outcome was unknown and the stored answer comes from the endpoint's journal:

- the caller holds it for that task, target and head: the stored answer;
- somebody else holds it, or the caller holds it for another task, target or head: 409 with the sentence a new acquire gets;
- nobody holds it: 409 "You no longer hold the merge slot: nobody holds it now. To acquire it again, send a new acquire with a new Idempotency-Key.";
- the slot or its context cannot be read: an error.

This is judged before anything records a success: a refused repeat adds no `committed` entry to the audit, and the stored answer is kept for the next try. If the first outcome was unknown, its `committed` entry is written when the answer goes out, unless it is there already. When a key is free again, and what a 503 `uncertain` means, is in "The rules of a repeated request" below.

The host's `coordinate` merge-acquire follows the same rule when a request with an `operation_id` is sent again: with another holder it answers `{"acquired": false, "holder": ...}` as a new acquire does.

**A held slot whose `.merge-context.json` cannot be read cannot be freed over the web.** The read answers 503 ("Merge-slot context cannot be read"), so the page shows no force-release, and the host route (`coordinate` merge-release) reads the same file and refuses too. It needs the host: an installation operator moves the unreadable `projects/PROJECT/.merge-context.json` aside (keep it; it is the record of who took the slot for what), after which the slot reads normally with no task shown, and a signed-in owner can force-release it from the page (or the holder can release it).

**The audit entry is written after the slot changes, and before the key is finished.** A server stopped after the slot changed leaves no committed audit entry until the identical request (the same `Idempotency-Key` and body) is retried; the retry writes the one entry, and returns the original result if that is still true (for an acquire: above). An entry that cannot be saved is answered 503 `uncertain`, with the same way on. The page keeps the key and offers "Retry the same request" after an uncertain answer, and says that it does not retry by itself.

Use the named Python client methods `merge_slot`, `acquire_merge_slot`, `release_merge_slot`, `force_release_merge_slot` (with an optional `expected_task=`) and `create_merge_slot`; the CLI is `http_client.py merge-slot PROJECT read|acquire|release|force-release|create` with `--task/--target`, or `--expected-holder/--reason`, and `--idempotency-key` for stable retries. The browser's API keeps the key for an uncertain intent. Every confirmed slot write records project/task, authenticated actor, holder before/after and operation id in the web audit; refusals use the existing rejected/denied audit path. Effect, receipt and crash boundaries are in [HTTP_MUTATION_PERSISTENCE.md](HTTP_MUTATION_PERSISTENCE.md).

For rollback, preserve the native project and existing sidecar together so the older kit continues to show the recorded web holder, and have a signed-in owner force-release that holder before rolling back or use the retained newer kit for the same recovery if the holder's identity no longer exists.

The first slot delivery used the existing context and journals. The lifecycle routes below add a separate host mark family and writer switch. The generic endpoint capability/project binding and second-process stale grant limitations retain their existing scope; the slot path validates its own exact project and capability and uses the supported single service process.

## Task lifecycle scope and facts over HTTP

`GET /v1/projects/{id}/tasks/{task}/lifecycle` requires project read permission and
returns the current scope and token, six native facts with evidence and reasons,
current contribution, standing independent approval, authenticated actor and write
affordances. The task page shows these values and the reasons an action is unavailable.
Every write requires current `coordinate` permission: a coordinator/owner session,
superuser, or personal agent with an active project coordinator grant whose owner
still holds the role. Worker credentials and ordinary contributor/viewer access
cannot write these records. This requirement applies with the host author and
coordinator settings OFF as well as ON.

The integration check (`GET .../tasks/{task}/integration-check`) is the read-only
merge verdict for the same records. It requires project read
permission (no `coordinate`), takes nothing and writes nothing. It answers
`task`, the current `contribution` and review state, five `checks` (`approval`,
`source_commit`, `slot`, `hold`, `reverted`), three `unchecked` rows
(`base_membership`, `tests`, `pushed_result`, each `known: false` because the
server has no code-host access), and `next`: the step ledger, the writes still owed
in order (scope, reviewed, integrated, the integrated mark, slot release). Each
ledger row carries its `route`, its `operation_id` (the identity its native event
records when the write was made), its `state` and its canonical `fact`. `state` is
`committed`, `not-attempted`, `unknown` (a native integration exists but its host
mark is not confirmed, or the step's last HTTP answer was uncertain) or `not-held`
for a slot that is not held. `fact` is the native event id for the scope and the
facts, the host mark sha256 for the integrated mark, and absent for a slot release
(which has no native fact; its `fact_note` says so). A not-yet-committed step whose
last lifecycle answer was uncertain reads `unknown` with the deterministic
operation identity the server used, so a coordinator retries that identity instead
of minting a new one; a committed row keeps its fact id and reports the last
response beside it as `response_state`. Audit activity from before this ledger
carries no step metadata and is ignored rather than guessed. A refused row is HTTP
200 with the writer's own sentence, not an error, so every reason is visible at
once; an absent task is 404. The optional `target` query is the branch name the
merge-slot acquire accepts. The route is classified read-only in `endpoint.py` and
`http_authority.py`, so it cannot take the slot, write a fact or merge.
`merge_ready` covers only the five checks; it does not turn the three unchecked
rows into a pass. The task page has a lazy "Integration check" panel for the
refused and unchecked rows.

| Route | Closed request body | Confirmed result |
| --- | --- | --- |
| `POST .../lifecycle/scope` | `scope`, `expected_scope_token`, `evidence`, `provenance`, optional `note` | 201 |
| `POST .../lifecycle/facts/{dimension}` | `scope`, `value`, `evidence`, `provenance`, optional `note`, `trigger` only for `pending` | 201 |

The scope has exactly `source_commit`, `integration_commit`, `release_id` and
`environment`. Use the GET token as `expected_scope_token`, or null when no scope
exists. Facts must name the current scope. Dimensions are `implemented`, `tested`,
`reviewed`, `integrated`, `deployed` and `live-verified`; values are `unknown`,
`pending`, `passed`, `failed` and `not-applicable`. Evidence/provenance and optional
note/trigger use the native lifecycle grammar. The service supplies attribution and
operation identity; do not send `actor`, authority, route, capability or verification
fields in the body. Scope compare-and-set controls never enter the native payload.

All values of `reviewed` and `integrated` require the current contribution's
standing independent approval, with no unresolved review requests. The approver
must be a different party from both author and current assignee, or a coordinator
agent that the project's `agent_approval: by-agent` setting lets through: the same
decision as the approve route, asked again from the present state on every read and
write (see "Integration follows the setting and the grant" under Coordinators below;
kittrial-5bb.560). The source must
equal the full approved commit, and the caller must hold the merge slot for this
task. These requirements are checked again under the project and configured
authority locks before the effect. Recording a fact writes evidence; it does not
merge code, deploy a release or perform a verification. Shared native policy
refusals are shown as complete sentences on the page.

An open native integration hold or a failed verifier attestation refuses every
`reviewed` and `integrated` value and merge-slot acquisition, including exact
retries through HTTP, backend result and endpoint receipt caches. The same native
hold sentences identify the record and who can clear it, and the page disables
those actions. Stored holds remain effective when `review_workflow_writes` is
OFF; that setting governs writing `attest`, `hold` and `release-hold`, which stay
host-only. The merge adapter forwards the configured setting to the native gate.
Releasing an explicit hold, or superseding a failed attestation as described in
[reviews](REVIEWS.md), restores eligibility subject to the ordinary source,
approval, party and slot checks. An `unknown` attestation remains visible and
does not itself hold a contribution.

Every write needs an `Idempotency-Key`. After an ambiguous response, keep the exact
body and key; the named client's `UncertainOutcome` retains the key. The browser
stores lifecycle intents in actor-scoped session storage before sending, and offers
an explicit identical retry after refresh/reload in that tab. It never retries
automatically. A 409 conflict requires a fresh read before a changed request;
an original ambiguous request still needs its original key/body to reconcile.
Current coordinate permission is required even for a cached successful retry.
Invalid closed fields/grammar return 422, authority denial 403 (an unreachable
project remains 404), conflicting scope/source/approval/slot 409, and unavailable
host state or uncertain outcome 503. A post-effect publication failure is uncertain.

Copied `http_client.py` methods are `lifecycle`, `set_lifecycle_scope` and
`record_lifecycle_fact`. The standard-library CLI is
`http_client.py lifecycle PROJECT TASK read|scope|fact`; writes take `--file` with
the HTTP JSON body, `--idempotency-key`, and `--dimension` for a fact. Reuse that
file and key when reconciling an ambiguous request. The same client has
`integration_check(project, task, target=None)` and `ledger(project, task,
target=None)` for the read-only merge check and its step ledger; the CLI is
`http_client.py integration-check PROJECT TASK [--target BRANCH]` for the whole
answer and `http_client.py ledger PROJECT TASK [--target BRANCH]` for the `task`,
`target`, `merge_ready` and `next` rows alone.

### The web-only merge and push recipe (an agent with its own repository credential)

This is the sequence for a coordinator agent that reaches Orchestra only over HTTP
and has its own repository-scoped credential. The server never merges, tests or
pushes; it records the coordinator's word, and `unchecked` says so.

1. **Read before touching the repository.** `GET .../tasks/{task}/integration-check`
   (or `http_client.py integration-check`/`ledger`). Stop on any refused `checks`
   row, and treat every `unchecked` row as unknown, never as a pass.
2. **Take the slot** with `POST .../merge-slot/acquire` for the task and target
   branch, with one stable `Idempotency-Key`.
3. **Fetch, check out and merge** in a clone the agent can push from. The approved
   commit is merged as a merge commit; the target branch is never force-pushed and
   the approved commit is never rewritten. The agent's repository credential is its
   own, scoped to that repository. It is never the server's credential, the
   Orchestra secret, or another person's credential.
4. **Run the project's tests** in that checkout and record the result as `tested`
   evidence if the project wants it on the tracker; it is not `integrated`.
5. **Push the target branch** with the agent's own credential. The server cannot see
   the push: the integration records it as the agent's word.
6. **Record the facts** with one stable `Idempotency-Key` per step: the scope with
   `source_commit` = the approved commit and `integration_commit` = the pushed merge
   commit, then `reviewed=passed`, then `integrated=passed` (which also publishes
   the host mark when the writer is enabled), then release the slot.
7. **Resume from the ledger after a failure.** Read the check again. Retry only the
   first row whose `state` is not `committed`, with the *same* `operation_id`/key
   and the identical body. `unknown` means the outcome was not observed: keep the
   identity, inspect canonical state, and reconcile. A `409` means state changed:
   read again before a changed request. Never mint a second identity to "fix" a
   native integration whose mark is missing; an operator repairs the mark family.

The push and its credential are the agent's own act and record. What stays a
person's step: approving the repository-scoped credential and deciding the agent
may push with it; the contribution approval unless a granted agent already holds
it; deciding whether the tests and merge base are enough when an `unchecked` row
says the server cannot know; a forced release of a slot; and every void, revert and
reconciliation.

### Passed integration marks and operator recovery

The installation's `web_lifecycle_mark_writes` switch defaults OFF independently
of `lifecycle_void_writes`. An operator inspects or changes it with
`admin.py --root RUNTIME web_lifecycle_mark_writes status|on|off --actor OPERATOR`.
Changes use the deployment lock and authority audit. Enable it only after backup
and restore readiness. With it OFF, `integrated=passed` is refused before native
effect with an operator remedy; scope and other authorized facts/values still work.
Reads and absent legacy families create no mark directory.

With it ON, the endpoint publishes one bounded host record after the native passed
integration event. `projects/PROJECT/.web-lifecycle-marks/<sha256>.json` binds the
exact project/task/event, payload, native author/time and trusted coordinate route.
The shared historical recorder reader accepts a current listed operator or an
exact valid host mark. A later grant/operator change or turning the writer OFF does
not erase issued authority. Marks confer no other operator/write permission;
ordinary exported JSON cannot manufacture them. Existing legacy native trust and
lifecycle VOID corrections retain their meaning.

The mark family is included in coordination backup, scheduled backup and project
backup-copy, with a bounded `.web-lifecycle-marks-manifest.json`. Restore verifies
the complete member set, hashes and restored native event bindings before clearing
`.web-lifecycle-marks-restore.json`. Missing expected/damaged families or an
interrupted restore retain explicit uncertainty. Preserve files and inspect the
native event and guarded operation journal before repair; do not delete a marker
to claim success. Exact restore retries can finish the same manifest. Legacy
backups without marks confer no marked eligibility. `restore-new` always creates
an unused, DIFFERENT project name. It preserves mark bytes as historical evidence,
but **every such restore loses marked eligibility in the destination** because
marks remain bound to the source project name. The command prints a loud warning;
rc 0 means the data restore succeeded, not that marked authority survived.
Lifecycle audit reports these integrations as questionable, and they cannot
qualify later contribution bases through mark authority. Preserve the complete
source backup and reconcile eligibility with an installation operator before
continuing integrations. Re-granting current web access does not rebind old marks.
A marks-free legacy sidecar restores no marks into its new destination; absence
in that backup does not prove the source never had marks. The low-level restore
refuses overwriting an existing family with a missing manifest, but that is not
the CLI's new-destination recovery path.

Mark directories are created with POSIX mode0700, files and restore markers with
mode0600. Group- or world-writable directories/members are reported unreadable
and confer no marked authority; preserve them for operator inspection before
repairing ownership/permissions. Windows ACL behavior requires separate host
validation; POSIX mode tests do not establish it.

Host ownership and operator restore are the trust boundary, not authenticated
origin. **Never use an older kit to back up or restore a project holding marks.**
Its backup can exit successfully, omit the family, and replace the complete
new-kit sidecar with a marks-free one; its restore refuses a sidecar containing
these new paths. Before downgrade, stop writers and take and retain an immutable,
complete new-kit native/sidecar/journal backup outside the older kit's backup
location. Preserve that kit and its restore procedure. Older readers ignore marks
and cannot use marked integrations as later bases. Restore using the mark-capable
kit, heed the renamed-destination warning, and reconcile eligibility before
resuming work.

The disposable `InProcessBackend` supports scope and ordinary facts, but refuses
all reviewed/integrated writes with an explicit host-backend limitation. It cannot
issue production host marks or represent a native held merge slot.

**Status:** runbook for the disposable `.19` implementation. It describes a
deployment shape but does not authorize one. No office hostname, certificate,
secret store, network policy or backup key is selected here; the office owner
supplies them. Nothing in this document was executed against a live host.

The service is `http_service.py` (wire protocol and authorization), backed by
`http_auth.py` (accounts, sessions, credentials, membership, audit, idempotency).
Both use the Python standard library only. `http_client.py` is the worker/CLI
transport; the existing SSH/local `client.py` transport is unchanged and remains
the operator path.

## 1. What the service is and is not

### Requirements governance storage

New creation intents opt into simple owner editing. Existing projects, old
interrupted creations and backups without governance history stay governed.
The project sidecars `.requirements-governance.json` and
`.requirements-governance-source.json`, the `.requirement-owner-requests/`
receipts and the outer operation journal are included in the same complete
backup/restore set. Restore-new preserves historical hashes and source bindings
before the destination merge slot is provisioned. Do not copy only the native
database and omit those files. See [Requirements](REQUIREMENTS.md) for snapshot
capture, owner authority, bearer/CSRF behavior and uncertain-write recovery.

It is an authenticated adapter to canonical coordination data: browser sessions
and project-scoped worker credentials gate every route, and organization is by
project membership (`owner`, `coordinator`, `contributor`, `viewer`) with a global superuser.

It is **not** a replacement for repository permissions, TLS termination, host
isolation, or the canonical database's own access controls. It never grants Git
merge, deployment or host authority.

## 2. Components and paths

| Item | Value |
| --- | --- |
| Service | `http_service.py` (stdlib `ThreadingHTTPServer`) |
| Auth core | `http_auth.py` |
| Client | `http_client.py` |
| Canonical binding | `--backend endpoint` (default) via `EndpointBackend` -> `endpoint.py`; `--backend inprocess` is a disposable local check only |
| Private state | one JSON document at `--state` (e.g. `<RUNTIME_ROOT>/http-state.json`) |
| Python | 3.10 or newer; no third-party packages |
| Listener | loopback by default (`127.0.0.1:8443`), fronted by the reverse proxy |

The state document contains only password verifiers, hashed session/credential
tokens, membership, idempotency records and audit events. It must live outside
source control on a private path owned by the service account.

The `endpoint` backend runs the canonical `endpoint.py` client as the service
account and is the only binding that touches canonical coordination data. The
HTTP layer never reads or writes canonical storage directly. The `inprocess`
backend keeps canonical records inside the service state and exists solely for
disposable local validation; it is not a deployment backend.

## 3. Provisioning a host (placeholders)

```sh
# 1. dedicated least-privilege account and private runtime root
sudo useradd --system --home <RUNTIME_ROOT> --shell /usr/sbin/nologin <SERVICE_USER>
sudo install -d -m 0700 -o <SERVICE_USER> -g <SERVICE_USER> <RUNTIME_ROOT>
sudo install -d -m 0700 -o <SERVICE_USER> -g <SERVICE_USER> <RUNTIME_ROOT>/secrets

# 2. the kit (pinned revision; no packages to install)
sudo -u <SERVICE_USER> git clone <KIT_REPO_URL> <RUNTIME_ROOT>/kit
cd <RUNTIME_ROOT>/kit && git checkout <PINNED_COMMIT>

# 3. one-time superuser bootstrap; there is no default or shared password.
#    Run it while the service is stopped: it takes the runtime lock and refuses
#    while a service holds that root. --root must name an existing runtime
#    directory (a path that is not one is refused with one sentence).
sudo -u <SERVICE_USER> python3 http_service.py \
  --state <RUNTIME_ROOT>/http-state.json --root <RUNTIME_ROOT> \
  --bootstrap-user <ADMIN_USERNAME>
# the operator types the password twice at the prompts; it is never echoed or logged
# (the password must have at least 5 characters; --password-min-length N changes that
#  minimum, 1 to 1024; see "Password rule")
```

Bootstrap refuses to run once any account exists, so it cannot silently reset a
live deployment. A mismatch between the two prompts creates no account. Create ordinary
accounts through the API and hand each user a single-use reset value; only redemption
changes the verifier.

The guard is only as good as `--root`: it locks the root you name, so naming a
different root while a service holds the real one gets past the lock and the new
account is lost as before.

## 4. Service unit

```ini
# /etc/systemd/system/orchestra-http.service  (placeholders, not installed here)
[Unit]
Description=Orchestra authenticated HTTP service
After=network-online.target

[Service]
User=<SERVICE_USER>
Group=<SERVICE_USER>
WorkingDirectory=<RUNTIME_ROOT>/kit
ExecStart=/usr/bin/python3 http_service.py \
  --state <RUNTIME_ROOT>/http-state.json \
  --host 127.0.0.1 --port 8443 \
  --backend endpoint \
  --endpoint <RUNTIME_ROOT>/kit/endpoint.py \
  --root <RUNTIME_ROOT> \
  --trusted-proxy 127.0.0.1
Restart=on-failure
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=<RUNTIME_ROOT>
UMask=0077

[Install]
WantedBy=multi-user.target
```

`--trusted-proxy ADDR` (repeatable, address or CIDR) names the peers whose
forwarded headers the service will believe. A reverse proxy on the same host is
`--trusted-proxy 127.0.0.1`. Enable it **only** for the configured proxy address:
forwarded headers from any other peer are ignored, so a client cannot spoof the
throttle key or claim `https`.
The service takes a forwarded client's address from the RIGHTMOST entry of
`X-Forwarded-For`, so the trusted proxy must APPEND the client's address (nginx
`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`, as below), never
pass a client's own header through unchanged; behind a chain of proxies only the
last hop would be seen. Sign-in limits are kept in the service's memory and a
restart resets them (docs/HTTP_TRANSPORT_DESIGN.md section 4).

`--connections-per-address N` (default 100; 1 to 200) is how many of the
service's 200 connections one client address may have open at once; one more
from it is closed at once. An IPv6 address is counted with its /64. A peer named
by `--trusted-proxy` is not limited as an address, because every client behind
it arrives from it: for the requests it forwards, N is how many requests of one
forwarded address are served at once, and one more is answered `503 busy` with
`Retry-After: 1` and `Connection: close` before its route begins. A forwarded
header from any other peer does not change which address a connection is
counted for.

`--logins-per-address N` (default 4; 1 to 16) is how many of the 16 log-ins in
flight one client address may have. A log-in over it waits up to 2 seconds for
one of its address's places (at most 12 of one address wait at once) and is then
answered `503 busy` with `Retry-After: 5`. A log-in that arrives from the
service's own host, or from a trusted proxy that forwarded no address (an SSH
tunnel), is not held to a share: everybody arrives from that address. See
docs/OFFICE_SERVICE.md ("Connections that say nothing" and the paragraphs about
log-ins) for what the limits stop, what they do not, and the measurements.

That last point is what makes browser cookies safe under the documented TLS
deployment. TLS terminates at the proxy, so the loopback connection to the
service is plaintext and is **not** treated as secure by itself. The service marks
the session cookie `Secure` only when the request arrived over TLS at the service
or when a trusted peer sent `X-Forwarded-Proto: https`. A plaintext loopback
request, or an `X-Forwarded-Proto` header from an untrusted peer, does not earn a
`Secure` cookie. The proxy must set `X-Forwarded-Proto https` (see section 5).

TLS may also terminate at the service itself with
`--cert <CERT_PATH> --key <KEY_PATH>` (TLS 1.2 minimum). The service refuses a
plaintext non-loopback listener unless `--allow-plaintext-non-loopback` is passed
explicitly for a disposable test.

## 5. Reverse proxy (example shape)

```nginx
# placeholders only; the office owner chooses the real hostname and certificate
server {
    listen 443 ssl;
    server_name <HOSTNAME>;
    ssl_certificate     <CERT_PATH>;
    ssl_certificate_key <KEY_PATH>;
    ssl_protocols TLSv1.2 TLSv1.3;

    client_max_body_size 300k;          # matches the service body bound

    location / {
        proxy_pass http://127.0.0.1:8443;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 60s;
    }
}
```

The proxy must reject or redirect plaintext, validate its certificate chain,
enforce a body limit, and preserve only the documented forwarding headers. It
should set `X-Forwarded-Proto https` and the service must name the proxy address
with `--trusted-proxy` for that header to be believed (section 4); otherwise
browser session cookies are issued without `Secure`. Do not add a wildcard CORS
origin: credentialed requests require an explicit origin list and the service
sends `Cache-Control: no-store` on every API response.

### Web interface on the same origin

The service also serves the browser interface from the kit's `web/` directory at
`/`, on the same origin as `/v1`, so the session cookie stays `SameSite=Strict` and
no CORS is needed. Proxy `/` as above; nothing else is required. Static serving is
anonymous `GET`/`HEAD` only, from a fixed allowlist (`index.html`, `css/`, `js/`,
`js/views/`, `img/`; `.html .css .js .svg .png .ico`), with no directory listing.
The raw path is checked before decoding, so dot and percent-encoded traversal never
match, and a symlink that resolves outside `web/` (or onto an excluded file) is
refused. `prototype.html`, `js/prototype.js`, `js/mock.js` and `web/data/` are never
served. Static responses carry `Content-Security-Policy: default-src 'self';
script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self';
frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `nosniff`,
`Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and `Cache-Control:
no-cache` with an `ETag`, so a redeploy is picked up on the next load.
`--web-root DIR` serves a different copy; `--no-web` turns the interface off and
leaves the JSON API unchanged.

Slice 1 of the interface covers sign-in, projects and members, tasks, claims,
contribution review and feedback. Requirements, decisions and records are hidden
from its navigation (the service has no routes for them yet) and a direct link
shows "not available on this server".

**Feedback is not built on the endpoint backend**, which is the backend of every
real installation: reading and sending it (`GET` and `POST
/v1/projects/{id}/feedback`) answer `501 not_implemented`, nothing is kept and no
idempotency key is held. The Feedback page says so ("Feedback is not available on
this server") and shows no form. Until it is built, what somebody found goes on the
task it concerns or to the people who run the project; a worker with the client has
`feedback` over SSH.

### Projects on the endpoint backend

With `--backend endpoint`, a project's tasks live in a canonical Beads project under
the runtime root, and only an operator creates one, on the coordination host. The web
service never creates it. A project is therefore made in two steps:

1. On the host, as the service account: `admin.py --root <RUNTIME_ROOT> add-project
   NAME` (2-24 lowercase letters or digits, starting with a letter).
2. In the web interface, a **superuser** registers it: Projects, "Register a project",
   canonical project name `NAME` and an optional display name. Through the API, this is
   `POST /v1/projects` with `{"project_id": "NAME", "name": ...}`.

The rules:
- Registration is superuser-only. Anyone else gets the same 403 whatever name they send,
  so the check that the canonical project exists cannot be used to probe for names.
- The project id is the canonical name. One canonical project is registered once; a
  second registration is refused with 409, naming the existing record (archived or not).
  An exact retry of a successful registration with the same `Idempotency-Key` replays
  its 201.
- A few names are reserved for the server's own routes and cannot be registered:
  `unconfirmed` is the upgrade check below (`GET /v1/projects/unconfirmed`). Registering
  one is refused with 422 before the host is asked, because the record could never be
  read back under its own name.
- Registration writes `registered_by` (the superuser who registered it) on the record.
  That mark is what makes the mapping count as superuser-backed, so it keeps working even
  if that superuser is later demoted. A record made by an older kit has no such mark; a
  confirmation backfills it, and see the limit on that below.
- If no initialized canonical project `NAME` exists, the request is refused with 422 and
  nothing is stored.
- Registering makes the superuser the project's only member (owner). Add members
  afterwards on its Members page.
- `GET /v1/sessions/current` reports `project_create`: `register` for a superuser,
  `operator-only` for anyone else. The Projects page shows the register form, or only the
  explanation.

**Records from before this rule.** An older kit let any account "create" a project from
the web interface. That wrote only an HTTP record with a `proj_...` id, which can never
match a canonical project, so its task pages failed. Such a record is now listed with
`usable: false` and a reason, the UI marks it "Not usable" with no task links, and its
task routes answer 409 instead of an endpoint error. Nothing is deleted. Archive each one
(the Archive button, or `POST /v1/projects/{id}/archive`), then create and register the
real project as above.

**Records with a canonical id from before this rule (the upgrade check).** Before
registration was limited to superusers, any account could create a record whose id was a
canonical project name and so become owner of that canonical project. Such a record is
served only when something shows a superuser stood behind it: the register route wrote it,
a superuser confirmed it, or its creator is a superuser today. Otherwise it is
**unconfirmed**: listed `usable: false` with `needs_confirmation: true`, and refused like
a `proj_...` record until a superuser decides. After every upgrade to this kit or later:

1. On the host, list the records the service will not serve. This reads the state file
   only, so it is safe beside a running service:
   `python3 http_service.py --state <STATE> --list-unconfirmed-projects`
   A superuser sees the same list in the web interface (Projects, "Projects to confirm
   or archive") and at `GET /v1/projects/unconfirmed`. Each entry names who created the
   record and every current member with their role. An empty list means nothing to do.
2. For each `unconfirmed` entry, a superuser either:
   - **confirms** it (`POST /v1/projects/{id}/confirm`, or Confirm on the page, which
     shows the creator and the members first). The canonical project must exist on the
     host. The members keep their access, so review them; the confirmation is recorded
     on the record (`confirmed_by`, `confirmed_at`) and in the audit log
     (`projects.confirm`), and it backfills `registered_by` when the record has no such
     mark, so the mapping stays superuser-backed if the confirming superuser is later
     demoted; or
   - **archives** it (`POST /v1/projects/{id}/archive`).
3. Archive each `no-canonical` entry (a `proj_...` id).

Registration writes the project record and its `registered_by` mark in one save, and
confirmation saves its confirmation and backfilled mark — putting them back if that
save raises — before committing a success receipt. A crash after that receipt can
replay only a durable effect. A crash after the effect but before the receipt leaves
an in-progress request that refuses the identical `Idempotency-Key` for the fixed
`idempotency_ttl` (24 hours; it is the module constant `IDEMPOTENCY_TTL_SECONDS`, not a
setting). The caller (a superuser on both routes) gets out with a new key (or none),
which is answered from the true state: a registration that is
already recorded answers 409 "already registered", and a confirmation of an
already-confirmed record answers 409 "This project needs no confirmation", while an
exact retry of the committed request replays its own answer.
See [HTTP mutation persistence](HTTP_MUTATION_PERSISTENCE.md) for the caller
inventory, crash probes and remaining audit persistence limit.

**The backfill's limit (a known exposure, not closed).** A confirmation backfills
`registered_by` only for a record that has no such mark, and a record can only be
confirmed while the backend will not serve it. A record whose creator is still a
superuser is *usable*, so the confirm route refuses it with 409 "This project needs no
confirmation" and the backfill **cannot** be applied yet. Demote that creator first (or
wait until nothing else makes the mapping superuser-backed) and the read turns unusable,
which is exactly when confirm works and stamps `registered_by` beside `confirmed_by`.
Until then such a record stays usable only for as long as someone is a superuser behind
it: demoting the creator without confirming first leaves it unusable, and the confirmation
is then available. There is deliberately no route that stamps the mark on a record the
service is already serving.

**What an unusable record still allows.** While a record is unconfirmed or has no
canonical project:
- Reads of the record, its members and its credentials work. Its task, review and queue
  routes answer 409 before any endpoint call. Usability is judged live on every read, not
  from the short read cache, so a record that becomes unusable (for example its creator is
  demoted) stops being served at once.
- Nothing that grants or extends access is accepted (409): adding a member or changing a
  role, issuing a worker credential, a new agent grant, or a new credential for an agent
  that already holds a grant on the record.
- Everything that removes access works: removing a member, revoking a worker credential,
  revoking an agent's grant, archiving. Cleaning up a suspicious record never requires
  confirming it first.
- The refusal is given only to a caller who may touch the thing being changed. On the agent
  routes an account that may not administer the agent gets the ordinary 404 `Agent not
  found` (and `Project not found` for a project its owner cannot see), never the
  unusable-record sentence, so the refusal cannot be used to probe for agent ids, record
  ids or their owners' memberships.
- **An archived unusable record** is a special case of the refusal: it cannot be confirmed
  (the confirm route refuses an archived record), so the 409 says so and names the route
  that works — removing the access being added (an agent grant, a membership, a
  credential). An agent that still holds a grant on an archived record therefore gets a new
  credential as soon as its owner removes that grant, instead of being told to confirm or
  archive a record that is already archived.

With `--backend inprocess` (disposable local validation) everything is service-local, so
"New project" still creates the project directly (`project_create: create`), and no record
is ever unusable or listed for confirmation.

### Setting a project up

Registering a project makes it exist; it does not make it ready. The web interface has
a page for what is left, **Set up** in the project's menu (`#/p/NAME/setup`), which an
owner is taken to straight after registering and which stays reachable from the project
(a line on the project page says how many steps are left while any is). It is for the
project's owners and for superusers; anyone else gets `403`. Through the API it is
`GET /v1/projects/{id}/setup`.

Eight steps. Each has a state (`done`, `todo`, `optional`, `unknown`, `unavailable`,
`not-applicable`), who can do it, and either where it is done in the web interface or
the exact command for the server. `remaining` counts the `todo` ones.

| Step | Read from | Who does it |
| --- | --- | --- |
| Members added | the project's members; `optional` while the caller is the only one | an owner (a superuser to add another owner) |
| Repository location recorded | the project's `repository` field | an owner, on the setup page |
| A first task defined | the task list (the project's merge slot row is not a task) | any member who may write tasks |
| A personal agent granted the project | the enabled agents granted this project | each member, for their own agent |
| A usable merge slot | the host's own read of the project's merge slot | an operator: the `merge-create` coordination operation, through `coordination.py` |
| Guidance set | the guidance record on the host | a current web project coordinator (including owner/superuser or an explicitly granted personal coordinator agent), or an operator: `PYTHON KIT/admin.py --root ROOT set-guidance NAME --actor OPERATOR --file FILE` |
| Onboarding set | the host | an operator: `PYTHON KIT/admin.py --root ROOT set-onboarding NAME --file FILE` |
| Covered by a scheduled backup | the host | an operator: a command that runs a backup now, and the `ExecStart` line for a schedule |

- **Who can do it holds for one person and for three.** Each step names a role, not a
  person. On an installation where one person is operator, superuser and owner, they do
  every step; where those are three people, the page tells the owner which steps are
  theirs and gives them the command to send to the operator for the rest.
- **What a host step gives to copy says what it is** (kittrial-5bb.200). A step carries
  `commands`, a list; each entry has a `label`, the `text`, a `note` and a `kind`:
  `shell` can be pasted into a shell on the server as it stands; `shell-fill` is a shell
  command with words to replace first, named in `replace` (`OPERATOR`, `FILE`);
  `unit-line` is a line of a systemd unit file and **not a command**. Every shell
  command begins as the host says its commands begin: the interpreter the kit runs
  under, `admin.py` of the installed kit, `--root` and the runtime, each through
  `install/current` where the installation has one. (`admin.py ...` alone is not on
  `PATH` and, in a release, deliberately not executable; the backup step used to show
  the unit-file line `ExecStart=...` as "the command", which a shell answers with
  `Permission denied`.) The backup step gives three entries: run a backup now, the line
  for a schedule with where it goes and how to check, and the check
  (`backup-status --require-complete`). `command` is still sent, with the first entry's
  text, for a page older than the service. An endpoint older than this answer cannot say
  how its commands begin: the entries then name `PYTHON`, `KIT` and `RUNTIME_ROOT` as
  words to replace.
- **The backup step says which of two things is missing**: a backup that has been run,
  and a schedule that will run the next. A project that was backed up once and is on no
  schedule reads `todo` with "What is missing is the schedule"; one with neither says
  both are missing. The step looks for an **enabled** systemd user timer of the service
  account (`beads-*backup*.timer`) that runs a `beads-*backup*.service` unit backing up
  this runtime, and says so: a schedule kept anywhere else is not seen. An operator who
  records that backups are scheduled elsewhere (`admin.py backup-schedule --note TEXT
  --actor OPERATOR`, operator allowlist) makes the step read done with the operator's
  own words, who recorded them and when; the statement is runtime-wide, never expires,
  and the server does not check it. Every set and clear is appended, with who and when,
  to `backups/backup-schedule-log.jsonl` (bounded to the newest 100 entries): the note
  itself is only the current statement, and the log is what says there was one. A
  hand-made note whose fields are not the expected strings, or that is a symlink, is
  read as no note, so one bad file never hides the other steps. Some installation paths
  (an interpreter or kit path holding a `$`, a quote, a backslash or a control character)
  get no unit line at all; the step then says so, with the reason, instead of printing a
  line systemd would reject.
- **The page runs nothing on the server.** The host steps show a command to copy; the
  web interface does not run it. One host step can also be done on the page: an owner
  may write the project's onboarding text there (see "Onboarding text from the setup
  page" below). The project Guidance page lets current coordinators set guidance, including owners, superusers and explicitly granted personal coordinator agents.
- **A step the server could not check is counted separately.** `remaining` counts the
  steps that are to do; `unchecked` counts the ones whose state could not be read. The
  page says "1 step could not be checked" and never "nothing is left" over such a step.
- **The host steps come through one read-only endpoint action, `setup-status`**, so the
  web service still reaches the host only through `endpoint.py`. It returns states with
  a version or a time and never guidance or onboarding text: guidance `set`, `not-set`,
  `unbound` or `unreadable` (the last two read as "to do", with the reason); onboarding
  `set` or `not-set`; the backup schedule `covered`, `not-covered`, `elsewhere` or
  `unknown` (`covered` only when an enabled `beads-*backup*.timer` runs a
  `beads-*backup*.service` unit that covers the project; `elsewhere` when an operator
  recorded a schedule note; drop-ins are not inspected; with `unknown` a `reason` of
  `no-account-home` or `unreadable`), the
  line that covers every project, and how the last backup run recorded the project.
  `endpoint.py` answers the action for any actor it accepts; `client.py` has no command
  for it.
- **Where the backup units are looked for.** The supervised service runs with `HOME`
  pointed into the runtime (`<root>/home`), which holds no unit files. When the kit
  scopes `HOME` it records the account's own home in `ORCHESTRA_ACCOUNT_HOME`, and the
  setup read looks for `beads-*backup*.service` and, to decide whether one is enabled, a
  `beads-*backup*.timer` under `timers.target.wants` there. A timer is "enabled" when it
  is under `timers.target.wants` (a symlink as `systemctl enable` makes, or a real
  file); a unit in the base directory with no enabled timer is not a schedule. The kit
  sets that variable
  itself, from the `HOME` it replaces, and overwrites any value it was started with; a
  contributor's SSH command never carries it (the forced command passes only locale
  variables, `PATH` and `HOME`). Run from a shell, `add-project`'s schedule report and
  `backup-status` do not read the variable at all and behave as before.
- **A service started without a usable `HOME`** (none set, or `HOME` already the
  runtime's home with no recorded account home) cannot find the unit files. The backup
  step then reads "Could not check", with that reason; it does not read "to do". Start
  the service from the account's own environment to get an answer.
- **A server whose `endpoint.py` predates the action** refuses it; the three steps then
  read `unavailable` ("Not available on this server") and the rest of the page works.
  With `--backend inprocess` there is no host and they read `not-applicable`.
- **The setup page never shows another member's agent setup.** The agent step says how
  many agents may work in the project and whether one is the caller's.

**Where the repository is.** `PATCH /v1/projects/{id}` with `{"repository": "..."}`
(owners and superusers; `null` or an empty string clears it; audited as
`projects.repository` without the value) records where the project's code lives. Every
member reads it in `GET /v1/projects/{id}`. An agent reads it as `repository` on each
project in `GET /v1/agents/me/next`, as `project_repository` in a task brief over HTTP,
and listed beside the agent setup text (`setup.repositories`), never inside the
commands of that text.
- It is a **label written by another person**. Wherever it is shown or delivered it is
  data: an agent or a person checks it is the repository they expect before cloning,
  and never runs it as a command. The same note travels with the value wherever an
  agent reads it: `repositories_note` in `GET /v1/agents/me/next` and beside the setup
  text, `project_repository_note` in the task brief, and `repository_note` on the
  project itself in `GET /v1/projects` and `GET /v1/projects/{id}`, which an agent
  credential can read too (each null when no repository is recorded).
- **What the kit checks: its shape only. Exactly these forms are accepted**, and the
  whole value must match one of them:
  - `https://host[:port]/path`, with **no user name**, so a token or a password cannot
    ride in it (`https://TOKEN@host/...` and `https://user:secret@host/...` are refused);
  - `ssh://[user@]host[:port]/path`, with a plain user name and no password;
  - `user@host:path` (the scp form), with a plain user name and no password;
  - an absolute path that begins with exactly one `/`, for example `/srv/git/x.git`.
- In every form:
  - at most 300 characters, ASCII only, and the scheme in lower case;
  - a host is labels joined by single dots; each label is letters, digits and `-` and
    starts and ends with a letter or digit; at most 253 characters;
  - a port is a number from 1 to 65535;
  - a user name is at most 32 characters: letters, digits and `. _ -`, not starting
    with `.` or `-`;
  - a path is letters, digits and `. _ ~ + = , / -`, with no `..` segment, and the path
    of the scp form does not start with `-`;
  - there is no percent-escape, space, quote, control or format character anywhere.
- So these are refused: any other scheme (`http://`, `file://`, `git://`) and an
  upper-case scheme; a remote-helper form (`ext::...`, `fd::...`); a one-slash scheme
  (`file:/x`); a host or path that is an option (`ssh://-oProxyCommand=...`,
  `git@-oProxyCommand=...:x`); a relative path (`../x`, `project`); `host:path` without a
  user name; a letter that is not ASCII in a host. The refusal never repeats the value.
- **Windows drive paths and network shares are refused** (`C:\git\x.git`, `C:/git/x.git`,
  `\\server\share\x.git`, `//server/share/x.git`). Git on another system reads `C:/x`
  as ssh to a host named `C`, and a share path opens a connection to the named host with
  the reader's own sign-in. Record a URL instead.
- **The kit does not judge where a host points.** `localhost`, an IP address and a
  link-local address are hosts like any other.
- **A token cannot be told from a name.** A user name or a path segment may be an
  access token and the rule cannot know. When one begins like a well-known token
  (`ghp_`, `github_pat_`, `glpat-`, `xoxb-`, `sk-`, `AKIA` and a few more) the value is
  still accepted, and the project carries `repository_warning`, which the setup page
  shows to the owner in red: every member and agent can read the value, so replace it
  and revoke the token. The list of beginnings is short and does not claim to be complete.
- **A value stored under an earlier rule is checked when it is read.** Nothing is
  rewritten. A stored value that no longer passes is not shown as the repository and is
  not delivered to agents: `repository` reads null, `repository_needs_attention` is true,
  and the setup step reads "to do" and says the recorded location no longer fits. An
  owner records it again.
- **What the kit does not check:** that the repository exists, that anyone can reach
  it, or that an agent's clone points at it.
- **The SSH brief does not carry it.** The field lives in this service's `--state`
  document, not in the canonical project, so `brief TASK` over SSH has no such field.
- It is part of the `--state` document, so the backup of that document in section 8
  covers it. A kit before this one reads a state file that has the field: its project
  routes return the record as it is stored, so the field still appears in them, and
  that kit has no route that changes it and no page that shows it.

### Handing a project to a coordinator

**The page and the route** (kittrial-5bb.442; docs/design/COORDINATOR_ONBOARDING_DESIGN.md §3): the page
**Hand this project to a coordinator** (`#/p/NAME/handover`, linked from the project's People, Agents and Settings pages and from Set up)
reads `GET /v1/projects/{id}/handover[?person=USER&agent=AGENT]`. It answers the steps for one member, each
with a state (`done`, `todo`, `waiting`, `failed`, `hidden`), a plain sentence, who does it, and the existing
page or route that fixes it. It writes nothing, and the page changes nothing itself.

| Step | Read from | Who fixes it |
| --- | --- | --- |
| Coordinator role | the member's role | an owner (Members) |
| Their agent has this project (only after the role, so no agent is made first) | the agents that have the project | the member, under My agents |
| Coordinator grant | the grant and, when it has no effect, why: agent switched off, account disabled, no longer a coordinator, granting owner no longer an owner | an owner (the project's Agents page) |
| Installation switches | `GET /v1/projects/{id}/switches`; an endpoint that cannot answer makes only this step say so | the operator, with the command shown |
| Agent approvals | the project's `agent_approval` setting | an owner |
| Set up after the grant | the agent has reached the server since the grant (`last_seen_at` later than `granted_at`) | the member, by opening the agent's set-up again |
| The agent's own first check | the agent's newest report about this project made after the grant: certificate, project listed, whose AGENT.md (kittrial-5bb.444) | the agent reports it; a failure is fixed by opening its set-up again |

**Who reads what:**
- **Any member:** their own walkthrough, with their own agents. An agent made before they were a member is named, so they know to tick the project on it.
- **An owner or superuser:** any member's (`person=`), seeing only the agents that already have the project. A missing agent is then said without naming any.
- **A coordinator:** any member's, without their agents, a grant's reasons, the set-up step or the agent's own check (`hidden`). An effective grant is shown, as the coordination panel shows it to any reader.
- **An agent:** its own steps only.
- **Refusals:**
  - anyone else asking for another member gets one `403` sentence, the same whoever the person is;
  - a `person` who is not a member is `404` for an owner or coordinator;
  - outsiders get `404`;
  - nobody signed in gets `401`.

**The hand-over note** (kittrial-5bb.443): a versioned plain-text note about the project, written for one member.
- **Routes:**
  - `PUT /v1/projects/{id}/handover/note` with `{text, for_person}` and an Idempotency-Key: an owner, or the current coordinator (a coordinator person, or an agent holding an effective grant). Answers `201`.
  - `GET .../handover/note`: any member. Answers the current version and the older ones by number.
  - `POST .../handover/note/acknowledge` with `{version}`: the person it is for, or their agent holding an effective grant. Only the current version: an older one is `409`.
- **Bounds:**
  - text is 1-8,000 characters (code points: the page counts them the same way), by the kit's shared plain-text rule;
  - `for_person` must be a member;
  - the last 20 versions are kept, and drops are counted and audited.
- **Where it shows:**
  - an unacknowledged note is the first entry of that agent's `GET /v1/agents/me/next` (`kind: handover-note`);
  - task briefs carry `handover`, a pointer: version, for whom, by whom, when, acknowledged;
  - the walkthrough shows it as two steps: the note was written, and it was acknowledged;
  - none of these carries the text.
- **It is data, not instructions:** a colleague's notes, shown as text.
- **Storage and backup:** it lives in the web service's state, so the coordination backup's HTTP-state pair carries it, and an older kit restoring that pair ignores it.

**The agent's own first check** (kittrial-5bb.444): the agent reports what it checked on its own PC, which the server cannot see.
- **Route:** `POST /v1/agents/me/checks`, with the agent's own credential only. The body is `{project, certificate: {sha256_matches}, first_read: {project_listed}, agent_md: {role}}`:
  - `sha256_matches` is true or false where the server serves its own certificate, and null (only null) where it serves none;
  - `project_listed` is true or false;
  - `role` is `coordinator`, `worker` or `unknown`.
  The answer is `201` with the report.
- **Bounds:**
  - every field is checked, and an unknown one is refused, `at` included: the time is the server's own `reported_at`;
  - at most 10 reports per agent a minute, then `429` with Retry-After (never more than 60 s); a 429 is not counted, and only the first one in a minute is audited;
  - the newest 5 are kept, on the agent's record;
  - one audit event per kept report.
- **Where it shows:** only as the walkthrough's step "The agent's own first check" (C2), and only for a report made after the grant, labelled "Reported by {agent} at {time}". No agent read shows it.
- **It is the agent's claim:** it grants nothing, no authority check reads it, and no other step changes with it.
- **The coordinator AGENT.md** has a "Your first check" section with the call that reports it, using `curl -K` like every other call.

**Program links** (kittrial-5bb.446; docs/design/PROGRAM_DESIGN.md section 2): an area joins a program project
through two reference entries, `program.area.<area>` in the program and `program.member-of` in the area.
- **The rule of a link:** it grants nothing. No role, grant or visibility comes with it.
- **Who makes a side count:** a person owner of that project, by accepting its record on the web, or an operator
  with `admin.py reference-apply`. The web accept and retire routes refuse anyone else for a `program.` key. Each
  side is checked live at every read: an owner who loses the role, or whose account is disabled, stops the side
  counting.
- **The read:** `GET /v1/projects/{id}/program-links`, at `CAP_READ`, 50 areas a page.
  - `as_program`: one row per admitted area, with this project's own side and one fact about the area, whether its
    side counts.
  - `as_area`: this project's own side and the same one fact about the program.
  - A missing, unreadable or unrelated area answers exactly like one that has not joined.
- **The host:** `ref links` lists one project's link records only; the web service alone puts the two sides
  together.

**Notes between coordinators** (kittrial-5bb.447): a coordinator of one project writes to the coordinator role of a
project linked with it in a program, and the addressed agents are woken.
- **Routes:**
  - `POST /v1/projects/{id}/notes` with `{to_project, text, reply_to?}` and an Idempotency-Key, at CAP_COORDINATE in
    the sending project;
  - `GET /v1/projects/{id}/notes?box=to|sent&state=all|unsettled` (CAP_COORDINATE, 50 a page);
  - `POST /v1/projects/{id}/notes/{note}/noted`;
  - `GET /v1/me/notes`.
- **The address:** checked live, the sending project's own link records first. A project it does not name is
  refused before anything of it is read. No right in the addressed project is needed, and every refusal of the
  address is one 404.
- **Who:** the sender, the reader and the one who marks a note noted hold the coordinator role or own the project
  (or are their agent holding the grant). A web superuser who is only a viewer is refused like any viewer.
- **Bounds:**
  - text 1-4,000 characters of plain text;
  - 30 notes an hour from one project to another, then `429` with Retry-After; only the first 429 in an hour is
    audited;
  - 1,000 notes kept per addressed project, the oldest settled first, with drops counted and audited.
- **The wake:**
  - an unsettled note is the first next action of the agents holding an effective coordinator grant in the
    addressed project, without its text;
  - it changes both wait forms' fingerprints;
  - with no note, the coordinator wait's fingerprint is exactly the CLI's.
- **Storage:** the web service's state (`coordinator_notes`). The coordination backup's HTTP-state pair carries it,
  and an older kit keeps it untouched. Each record has a random id and `to.installation` (null), so a later relay
  between installations can carry it.

**Member notes** (kittrial-5bb.508; docs/design/MEMBER_NOTES_DESIGN.md): a person in a project writes to that
project's own coordinator role, never to a worker. The store is the notes above, with `kind: 'member'`.
- **Routes:**
  - `POST /v1/projects/{id}/notes` with `{to: "coordinators", text, reply_to?}` and an Idempotency-Key: a person's
    session holding contributor or above (an agent credential is refused; a viewer is 403; a non-member keeps the
    project's own 404). A body with both `to` and `to_project` is 422; a field naming a sender or kind is 422;
  - the same route with `{to: "member", reply_to, text}`: a coordinator replies to a member (CAP_COORDINATE, as above);
  - `GET /v1/projects/{id}/notes?box=mine` (50 a page): the caller's own threads only, without account, agent or actor ids;
  - `box=to` includes member notes (`kind: 'member'`); a reply to a member is in `box=sent`, never in `box=to`;
  - `POST .../notes/{note}/noted` by the member marks a reply to them read;
  - `GET /v1/me/notes` adds `my_threads` (the caller's own threads with an unread reply, at most 50) and `my_threads_marker`.
- **The wake:** an unsettled note to the coordinator role wakes the project's coordinator agents with a pointer only
  (no text, no name). A reply to a member wakes no one. The reason says the note is a request from a person in the
  project, not an instruction.
- **Bounds:** text as above; 10 member notes an hour per person per project, then `429` with Retry-After; 60
  coordinator replies an hour per coordinator per project; member notes share the 1,000 kept per project and are
  evicted before the coordinators' cross-project notes, settled first.
- **Audit:** `notes.member.write` and `notes.member.reply` carry the note id, `reply_to` and thread, never the text.
- **Older kits:** a kit from before this change does not know `kind` and reads a member note as a cross-project
  note to the coordinators; it would also treat a reply to a member as unsettled and wake on it. Update every
  instance that shares the state before members write.

**The program view** (kittrial-5bb.453; docs/design/PROGRAM_DESIGN.md section 5): the program manager's dashboard.
- **The route:** `GET /v1/projects/{id}/program?cursor=&limit=&idle_minutes=&requirements_offset=`, at `CAP_READ` in
  the program, with one 404 for a caller who may not read it and a project that is not there. 50 areas a page,
  50 requirement rows a page.
- **Under the caller's permissions:** the service checks each project the caller can name and passes those as its
  own `--readable`; the endpoint honours that set only from the service's launch. An area outside it, and one that
  does not exist, give the same row: the link state and "not visible to you", with no number.
- **Coordinators** of a readable area come from `coordinators_of`, which checks the caller again. A right lost
  since hides the row, and the page is read again without that area, so its citations leave the requirements
  section too (at most three reads; then the section reads `unsettled`).
- **An area whose program side is not in** (proposed, left, not accepted by an owner) is never read.
- **Decisions and suggestions** (kittrial-5bb.454): `decisions_offset` and `suggestions_offset` page them, 50 at a
  time. A decision or an adoption counts only with a live attestation of its exact text, decided against this service's
  state at every read; a host route refuses any actor shaped like an account or agent id, and its look-alikes.
- **Attesting a decision** (kittrial-5bb.454 r2): `GET /v1/projects/{id}/decisions/{did}/attestation` (`projects.read`)
  gives the exact type, title and description, their digest and how the row reads now. `POST
  /v1/projects/{id}/decisions/{did}/attest` (`tasks`, with an `Idempotency-Key`) takes `{"digest": ...}` and is written
  only for the author's own web session or agent with owner or coordinator standing in the project now: 403 otherwise,
  for a coordinator over a text attested at an owner's level, and for a coordinator over a row whose old attestation can no
  longer be read (a lost journal, or a restore), which only an owner or an operator attests again; 404 for a row that is
  not a decision; 409 when the text
  changed since it was read. A row carrying `Adopts:` or `Authorises:` pins the program decision's attestation id: it
  needs that decision readable by the caller now (the same 403 for an unreadable program, no such project and no such
  decision), and 409 for another attestation or a decision that does not count. For a decision that counts, the read also
  gives `attestation_id`, `adopt_line` and `authorise_line` to copy.
  The server fills in the author, how it came and the time. `http_client.py
  decision-attestation` and `decision-attest` call them, and the decision's page has the button. Any later edit reads
  `attestation-stale` and binds nothing.
- **Status, type and labels of an attested decision**, and of any decision row carrying an attestation comment or a `Binds:`,
  `Owner-only:`, `Adopts: decision:`, `Per: decision:` or `Authorises: decision:` line (kittrial-5bb.454 r2): `PATCH .../tasks/{id}` with `status`, a claim,
  and the same changes through any other web route answer 403 unless the caller has the standing the row's records ask
  for (see "The gate" in docs/design/PROGRAM_DESIGN.md §6, as built). An edit of the title or description is not refused:
  it makes the row stale, which removes a binding and never makes one.
- **The Program page** is in the menu of a project with an accepted `program.area.*` side: a flag kept in the web
  state (`program_flags`), recomputed by every program read and by a web accept or retire of a `program.` key.
  An older kit leaves it untouched; a stale flag only shows or hides the link.

### Creating a project from the web interface

An operator creates a project on the host (`admin.py add-project NAME`) and a superuser
registers it. A named account can also be allowed to do both in one step.

**The grant.** A superuser allows an account to create projects, with a limit on how
many it may have at one time: `PUT /v1/accounts/{id}/project-grant` with
`{"limit": N}` (1 to 100; 5 when left out), `DELETE` to take it away. Session authority
only. Each change is audited as `accounts.project-grant` with the superuser, the account
and the limit. The People page has a panel "Who may create projects".
- A superuser may always create, without a limit.
- **An agent or worker credential never may**, whoever owns it: the capability is
  refused for every credential.
- **The limit counts** the projects that account created that are not archived, plus any
  name it holds on the host through a creation that has not finished. Handing a project
  to another owner does not free a place. Archiving it does.
- **The server has a limit of its own**, set by an operator (20 unless changed): the
  number of project databases it holds. It counts every database, also those of archived
  and retired projects and of creations that did not finish, because none is ever
  dropped. So an account that creates, archives and creates again stays within its own
  limit and still fills the server. At the server's limit a creation is refused with
  "This server is at its limit of projects, so no new one can be created. Ask an operator
  of the server to raise the limit or to make room." The answer gives no numbers: they
  would say how many projects other people have. A superuser sees the numbers on the
  Projects page, in `GET /v1/project-creations` (`server`) and on a project's setup page.
  Why there is a limit: see OPERATIONS.md, "The cost of many projects on one server".
- **What the page is told matches what the endpoint will answer.** `project_host_create`
  in `GET /v1/sessions/current` counts the names the account holds on the host (`held`),
  and its `reason` is `limit` (the account's own) or `server-limit`.

**Creating.** `POST /v1/projects` with `{"project_id": NAME, "name": "...", "create": true}`.
Without `"create": true` the route registers an existing project, as before.
- The name follows the host rule: 2 to 24 lowercase letters or digits, starting with a
  letter.
- The service asks the host through one endpoint action, `create-project`, which runs
  the same code as `add-project`: database, settings, backup target, merge slot and a
  first backup.
- **It takes from a few seconds to a few minutes**: about six seconds on a server with
  no other project and about one second more for each project database the server
  already holds (measured; see OPERATIONS.md). The action has its own timeout,
  `--create-timeout` (900 seconds), separate from `--endpoint-timeout`.
- **Nothing else waits for it.** The creation is done in three steps: the request is
  reserved under the service's authority lock (the grant, both limits and the name are
  checked, and the name is held from that moment), the project is initialized with that
  lock released, and the result is confirmed under the lock again. While a project is
  being created every other request is served as usual: reads, task writes in any
  project, grants, sign-ins.
- **One creation at a time.** A second creation while one runs answers 503 `busy` at
  once, with `Retry-After: 60` and "Another project is being created on this server. Try
  again in a minute." Nothing was done; the same request can be sent again.
- **If the grant is revoked or the account disabled while the project is being made**,
  the request is refused (403) and the project stays on the host, complete and not
  registered. A superuser sees it on the Projects page as "Made, not registered" and
  either registers it (Register a project, with that name: the entry's "Register…" button
  fills the name in and sends nothing) or has an operator retire it. The
  same holds if the server is over its limit when the work ends.
- **The project appears in the web interface only after the host reports it created**,
  first backup included. The creator is its only member, as owner, and is sent to the
  setup page. Only a superuser adds a second owner.
- The audit record `projects.host-create` names the account, the limit of its grant and
  the count the creation brings it to.
- **Refusals.** An account without the grant gets the same 403 as on the register route,
  whatever name it sends, so the answer cannot be used to learn which names exist. An
  account with the grant may learn that a name is not available: one sentence, the same
  for a name that is taken, held by another creation, or retired. A refusal leaves
  nothing behind: no directory, no database, no record.
- **Where the backup schedule names projects one by one**, the new project is not
  covered until an operator adds it. The setup page says so and shows the line.

**Who can call the host action.** `create-project` (and the list and onboarding actions
below) is accepted by `endpoint.py` only when the process was started with the web
service's authority arguments and the request carries the live-authority descriptor of a
signed-in account. The endpoint then checks the grant and the limit itself, against the
live authority store and under its lock, and the limit once more under the host's own
creation lock.
- **Where contributor keys are confined to the forced command** (`ssh_forced_command.py`),
  an SSH caller cannot reach the action: the forced command drops the authority
  arguments, and the endpoint refuses the action without them.
- **Where a key is not confined**, its holder has a shell as the service account and can
  already run `admin.py add-project`. The action gives such a caller nothing new, and
  nothing here stops them.

**One creation at a time on the host.** The creation lock is per HOST, not per project:
while any creation runs (`add-project` or this interface), another `add-project` or
`restore-new` of a different name is refused at once and told which project is being
made (kittrial-5bb.225 item 1). An operator's multi-create script should wait and retry
when it reads that sentence.

**When a creation stops half way.** The host keeps one record per creation in
`<root>/project-creations/NAME.json`: the intent is written before the first write and
the result after the last. `admin.py add-project` keeps the same record, so a creation it
stopped half way through is finished or removed with the same two commands
(kittrial-5bb.176).
- **Nothing was made yet** (no directory, or an empty one): the request answers 409
  "The project could not be created and nothing was made. Try again; if it fails again,
  ask an operator of the server." The same request can be sent again. The cause is not
  in the answer (it may name paths and commands of the host); the operator finds it in
  `<root>/project-creations/last-failure.txt` (the newest failure, the step it happened
  at, and the four before it under `earlier`).
- **No answer to a person carries host text** (kittrial-5bb.143). A creation answers a
  refusal with one of its own sentences and nothing else, whatever went wrong on the
  host: a record that cannot be read, a directory that cannot be written, a journal
  that is not a database. The sentence is chosen by what is on the host, not from the
  error:
  - a creation record of that name that cannot be read: "Project name NAME is not
    available: choose another name". The name is held until an operator has set the
    record aside (below). No request can adopt or resume such a record, whatever it
    claims.
  - the project was made and the last step failed (the operation journal
    `project-creations/operations.sqlite3` could not be used): "Project NAME was made
    on the server, but it could not be registered in the web interface. Ask an operator
    of the server to look at it. When that is repaired, create it again with the same
    name: nothing is made twice, it is only registered. Do not create it under another
    name." It is listed for a superuser as made and not registered. After the repair
    the same person sends the creation again and it is registered.
  - the project was made and the last step could not get its lock in time: 503 `busy`
    with `Retry-After`, "Project NAME was made on the server; registering it had to
    wait for a lock. Send the same request again in a moment: nothing is made twice."
    (not the endpoint's general "Nothing was done", which would not be true here).
    Sent again, the request registers it.
  - The web service applies the same rule on its side: it puts the endpoint's line in
    its 409 only when the line is, whole, one of those sentences. Anything else
    becomes "The project could not be created, or was only partly made. Ask an
    operator of the server to look before you try again.", and the line goes to the
    service's log (`create-project NAME answered a line that is not a creation
    sentence: ...`). This also covers an endpoint older than the rule.
- **A refused follow-on base arrives whole** (kittrial-5bb.158). A canonical refusal's last
  line is handed on up to 200 characters (6000 for a checkpoint, which lists every
  problem). The follow-on base refusal of the review action is longer, and cut at 200 it
  lost its reason, the recorder's name and what an operator must do. When the line is
  exactly that sentence (`review_workflow.BASE_REFUSAL`: the kit's own words, hexadecimal
  commit ids, a recorder name of a constrained shape) it is handed on whole, up to 1500
  characters, and it is the `message` of the 422 as well as the `detail`. No other line
  gets the larger limit, so a caller's own text is never echoed back at that length.
- **What a caller without the web service reads** (kittrial-5bb.149, .158). Over SSH the
  endpoint's own lines arrive as they are: its busy line names the lock file it waited
  for, and its refusal when `deployment.private.json` cannot be read names that file.
  That caller is somebody who was given the endpoint. The web service does not pass the
  busy line on (below). A configuration file that cannot be read is answered 503 with no
  path from the release that contains kittrial-5bb.156; before it, a member's request is
  answered 422 with the endpoint's line.
- **Busy, on every route** (kittrial-5bb.149). When the endpoint could not get a lock in
  time it answers return code 75 with a line that names the lock file. The service does
  not pass that line on. A read answers 503 `busy` with `Retry-After` and the service's
  own sentence, "The server is busy and this request was not completed. Send it again in
  a moment."; the endpoint's line, which says which lock, is in the service's log
  (`busy: the endpoint answered return code 75 for ACTION: ...`). A write that the
  service holds an operation identity for keeps its more careful answer, 503
  `uncertain` ("reconcile with the same idempotency key"), which names no path either.
  A creation passes on only its own two busy sentences (another creation is running;
  the project is made and registering it had to wait).
- **A write the service cannot answer for: "cannot say"** (kittrial-5bb.149, .156). The
  service saves its own state under a lock it shares with the endpoint. When a wait for
  that lock runs out after a route began, a write is answered 503 `uncertain`, with no
  `Retry-After`: the request may have been carried out (a creation was made and
  registered, and only the save could not be done). Which sentence depends on the
  request:
  - with an `Idempotency-Key`: "The server was busy and cannot say whether this request
    was carried out. Look before you repeat it, or send it again with the same
    idempotency key." Sending it again with the same key is safe: it is answered with
    what happened.
  - without one: "... Look before you repeat it: sent again without an idempotency key,
    it may be carried out twice." A task create repeated blindly is a second task. The
    web interface always sends a key.
  - the same rule for the other uncertain answer of a write ("The operation may have
    committed; reconcile with the same idempotency key" or, without a key, "The
    operation may have committed. Look before you repeat it: ...").
  - a log-in (`POST /v1/sessions`) is answered 503 `busy` instead ("not completed. Send
    it again in a moment."): a session that was made and not answered is one nobody
    holds. So is any write whose wait ran out before its route began.
- **A refusal is answered as it is while the lock is held** (kittrial-5bb.156). The audit
  entry of a refused write is saved without a long wait (5 seconds the first time, then
  no wait at all until a save succeeds). When it cannot be saved it stays in the
  service's memory and is written with the next save, and the log says `busy: the audit
  entry of a refusal was not saved ...`. So "Project NAME was made on the server;
  registering it had to wait for a lock" reaches the creator also when the lock stays
  held longer than the service's own wait.
- **A creator who asks again for a project they already have** (kittrial-5bb.156). The
  web record of a host-created project keeps a digest of the request that registered it
  (`host_created.operation`). The same request sent again, with the same idempotency
  key, is sent to the endpoint, whose journal answers what happened, and is answered 201
  with the project: this is what follows a "cannot say". Any other creation request for
  that name from its creator (a new key, or none) is answered 409 "You already have
  project NAME: you created it on this server on DATE. Nothing was made again." with
  `detail` `{"project": NAME, "state": "yours"}`; the page shows it as a notice with a
  link, not as an error on the name. The date is the web record's own. Only the account
  the project is registered to by its own creation, and that is still a member of it,
  gets that sentence. Every other account gets "Project name NAME is not available:
  choose another name", with nothing about who has the name or since when. A record
  written by an earlier kit has no digest, so its creator's repeat with the old key is
  answered with the 409 sentence, not 201. Three more cases:
  - The same request from **another session** of the same account (logged in again; the
    page keeps its key). The endpoint's operation identity belongs to the session that
    made the project, so it will not answer from its journal; the service answers the
    409 "You already have project NAME ..." (not "could not be created").
  - A project an operator has since **retired on the host** (`admin.py retire-project`)
    keeps its web record. Its creator is told 409 "You created project NAME on this
    server on DATE, and it has since been retired there, so it is no longer served. The
    name is not available: choose another name.", `detail` `{"project": NAME, "state":
    "retired"}`, shown on the name like any other refusal, with no link. The service
    reads that from the root itself (no endpoint process, no lock).
  - The digest is the service's own. It is not part of the project view any reader gets.
- **Authentication activity is saved at most once per 60-second stamp window** for
  each live session or credential under ordinary operation (kittrial-5bb.592).
  A credential's first use can be saved immediately. A due activity stamp travels
  with a state-changing route's save when one is available. A read or a successful
  replay can try an optional save without waiting for the state file lock. Agent
  presence in the serving process uses the latest successful in-memory observation.
  Other processes and a restart
  read the durable observation.
  - The service and the canonical endpoint use the same durable session deadlines.
    A pending observation never authorizes a request. If a stamp cannot be saved or
    is lost in a crash, the session can expire earlier. A clean shutdown gives any
    still-live observations one final bounded attempt and uses each observation's
    timestamp.
  - Linux checks a stable, pinned file generation with a stat. The generation is
    the file's device, inode, mtime, ctime and size, so an in-place overwrite that
    puts the mtime back is still seen (unless it lands in the same kernel clock
    tick, a few milliseconds, as the previous write). If the file changes, the service checks the
    new generation under the state file's lock before using it. Windows and macOS
    read the file without the lock, one bounded read at a time, relying on the
    atomic replace every kit writer uses (msvcrt has no shared lock, so a locked read
    there waited on every writer). There, both sides of the "did the file change while
    it was read" check come from the same call, an open handle's fstat: from Python
    3.12 a Windows path stat and a handle fstat report different ctimes for the same
    file (kittrial-5bb.592 r3). On Windows a replace that meets a reader's open
    handle is retried for up to 2 seconds; if it is still refused the change stays in
    memory, unsaved, and the request answers busy, so a write is never lost. A saved
    revocation is seen by the next authentication in another service process.
  - A request is checked against the file it began on. If another process saves
    while a route runs, a read (GET, HEAD) loads the newer file and runs again, at
    most twice more; a write answers busy and changes nothing (kittrial-5bb.592 r3).
  - A save based on an older generation fails. If this process then holds unsaved
    changes (a refusal's audit entry, or a narrowing whose save failed), the next
    request reconciles them onto the newer file instead of answering 503 until a
    restart (kittrial-5bb.592 r2). It carries over only appended audit entries and
    narrowings: a flag such as revoked, disabled or archived set, enabled cleared, an
    entry removed (a session, a credential, an invite, a reset token, a membership), a
    role lowered, an item removed from a list. Removing a field of a record is never
    carried (r3). Appended audit entries are this process's own objects, so two equal
    entries are both kept; a process that started before the file existed reconciles
    onto the first file another process wrote. A use stamp is carried
    only onto a record the newer file still has live, and never moves a deadline past
    the newer file's. Anything else it held, such as a session or credential the newer
    file does not have, is dropped. One `state.reconcile` audit event and a line on
    stderr name what was dropped. Where both changed the same value, the narrower one
    is kept.
  - Under failing saves an active session now ends at its durable deadline, where
    base kept it alive in memory. A wall clock stepped back lowers the session's raw
    last-use time in memory at once and tries to save it, also for a write request's
    stamp; until it is saved it stays due, and a reload keeps it. So idle time counts
    from the real use. A stamp taken before another process lowered that time only
    ever narrows it, even once the clock has passed the stamp again (r3). A cookie write refused for its
    CSRF token does not count as a use.
    The private host notes adapter also checks the current generation before each
    operation and each wait read.
  - Authority saves and the existing audit and first-credential-write records keep
    their own persistence rules. The canonical endpoint still checks durable live
    authority before an effect. Login and mutation saves can wait for the state lock.
- **The server's configuration file cannot be read** (kittrial-5bb.156). Every failure
  to read `deployment.private.json` is one fault of the server: the file is not there,
  is not a regular file (a directory, a dangling link, a FIFO: refused at once, the
  endpoint does not wait on a FIFO), cannot be opened (closed to the service's user,
  for example), is not text, is not JSON (cut
  short), is not a JSON object, has no `password`, or has an `operators` or `verifiers`
  that is not a list. The endpoint's line names the file with the parser's or the
  system's words; the endpoint marks that answer (`"fault": "configuration"`), and the
  service answers 503 `server_configuration`, "The server's configuration cannot be
  read, so this request was not carried out. Ask an operator of the server to look.",
  on every route, for reads and writes alike. The line is in the service's log only
  (`configuration: the endpoint could not read the deployment configuration for
  ACTION: ...`). What is and is not stopped:
  - The file is read **only where it is used**. A request that needs nothing from it is
    answered as if it were whole: reading, setting and clearing a project's onboarding
    text, for example. Everything that starts bd needs it (the database password is in
    it), so task reads and every write are refused while it is damaged. Creating a
    project is refused with the same answer (not "could not be created; try again":
    trying again does not help).
  - A write that reserves an operation identity reads the file before it reserves, so
    it is refused with nothing done and its idempotency key stays usable: the same
    request works once the file is repaired. (Read for the first time inside the guarded
    write, it left the operation "outcome unknown" with nothing written, and the same
    key answered that until the reservation expired.)
  - Any `admin.py` command on the host names the file, as before. A caller who reaches
    the endpoint without the web service still reads the endpoint's own line.
- **Restart the web service in the same step as the files** (kittrial-5bb.156). The
  service is a long-running process and the endpoint is started anew for every request,
  so replacing the kit's files changes the endpoint at once and the service only when it
  is restarted. A service of the previous kit left running over the new endpoint applies
  the old rules to the new answers: it was seen to register, for a superuser, a
  half-made project whose creation record is damaged (201), which the new service
  refuses (409). Replace the files and restart the service together.
- **A registered project does not depend on its creation record** (kittrial-5bb.149).
  The endpoint serves a project that is initialized and whose creation record is
  absent, finished or damaged; it refuses one whose record reads running, incomplete or
  stalled, and one that was never initialized whatever became of its record. So the
  members of a working project keep it when that file is damaged. The damaged record
  still holds the name against a creation, still counts toward the server's limit and
  still blocks registration: the register route asks the host (`setup-status`,
  `creation_record`) and answers 409 "The creation record of project NAME is damaged;
  an operator must look at it first". Both lists flag such a project: "projects/NAME is
  initialized and is SERVED WITH A DAMAGED CREATION RECORD", with the command to set the
  record aside. The cost: an unfinished, unregistered creation whose record is then
  damaged is reachable by a caller who reaches the endpoint without the web service,
  as a project an operator made is.
- **A file in `project-creations/` whose name no project can have** (`UPPER.json`,
  `a.json`) is not a creation: it holds no name, is not counted, and both lists show it
  as `not-a-record` with one instruction, to move it out of that directory.
  `remove-creation` takes project names only.
- **A creation record that cannot be read** (not JSON, the wrong shape, another
  project's, a directory, a symlink, or a file the service account cannot open, as
  after a restore under another user) reads `damaged` in both lists. It holds its name, and it counts toward the
  server's limit of project databases, because it may stand for one. A creation of
  another name is not held up by it. The operator looks at the file and then runs
  `admin.py remove-creation NAME --actor OPERATOR --reason REASON`: for a damaged
  record that command **only sets the record aside**, as
  `project-creations/NAME.json.damaged-<UTC stamp>`, and touches nothing else, because
  what the record stood for is not known. If nothing is under `projects/NAME` the name
  is then free. If something is, it is then a project with no creation record: a
  superuser registers it if it is complete, or the operator retires it
  (`admin.py retire-project NAME`).
- **Something was made** (the database exists; a later step stopped): the request
  answers 409 with a sentence that names the project and says an operator must finish
  or remove it. Nothing is registered in the web interface, so no member, list or agent
  sees the project. The name is held and counts toward the creator's limit. **The kit
  never removes it**: that would mean dropping a database from a web request.
- **The process was killed**: the request that was running answers 503 "outcome unknown".
  The record still says what was started. Sent again, with the same idempotency key or a
  new one, the request is answered from that record: it resumes when nothing was made, and otherwise answers 409 with the sentence
  that an operator must finish or remove it. What the record reads as afterwards:
  - `incomplete`, when something was made;
  - `stalled`, when nothing was made (the kill came before the first write). It holds
    the name and a place. The same request resumes it; `remove-creation` clears it and
    frees the name, because no database exists for it.
  - A creation killed **during** `bd init` is `incomplete` and cannot be finished: the
    database may exist half made. `remove-creation` retires it and **the name is lost
    for good**, as for any retired project. The messages say so.
- **A creation that is running reads `running`**, not incomplete, and has no command:
  wait for it.
- **Nothing is served from a creation that has not finished**, and it cannot be
  registered. The endpoint answers every request for it "Unknown/uninitialized project:
  ... is a creation that has not finished", so the plain register route
  (`POST /v1/projects` without `create`) refuses it too, with 409 and that sentence. It
  has no backup target, merge slot or first backup yet.
- **A superuser sees every such creation** on the Projects page ("Projects on the
  server") and in `GET /v1/project-creations`: `items` (running, incomplete, stalled or
  damaged, each with who started it, the step it stopped at and the command for that
  reading), `unregistered` (made and not registered) and `server` (`used`, `limit`).
  An entry whose `by` is `host` was made by an operator with `admin.py add-project`, and
  the page says so ("Started on the server by an operator"); any other entry was started
  from the web interface by the account it names. `unrecorded` lists the initialized
  projects of the runtime that are not registered here and have no creation record (made
  before creation records existed, restored from a backup, or whose record was set
  aside), read through the web-service-only `host-projects` action (below); the page
  shows them as "On the server, not registered", names nobody as their maker and gives
  them the same "Register…" button. `host_projects` is `available`, or `unavailable`
  (the endpoint predates the read) or `unknown` (it could not be asked), and the page
  says so when the list could not be read.
- **To finish it**, an operator runs `admin.py finish-project NAME`. It works when the
  project was initialized (`projects/NAME/.beads/metadata.json` exists): the settings,
  the backup target, the merge slot and a backup are each done or done again. The
  creator then creates the project again in the web interface with the same name, which
  registers it without doing the work twice; or a superuser registers it.
- **To remove it**, an operator runs
  `admin.py remove-creation NAME --actor OPERATOR --reason REASON`. It acts only on a
  creation that reads `incomplete` or `stalled`. It refuses a finished project, a name
  with no creation record and a creation that is running, and changes nothing then. For
  an incomplete one the directory moves to `retired/`, nothing is deleted and the name
  stays retired; for a stalled one only the record is removed and the name is free. The
  creator's place is free again either way. `retire-project --force` is not the command
  for this: aimed at the wrong name it retires a healthy project.
- `retire-project` and `remove-creation` both refuse while a creation is running.
- `admin.py project-creations` lists every record; `--attention` lists the ones that are
  running or need an operator, each with its command; `--usage` prints how many project
  databases the server holds and its limit; `--set-server-limit N --actor OPERATOR` sets
  the limit (a listed operator; audited in `deployment.private.json`).
- **`admin.py backup --all` is incomplete while an initialized creation is unfinished**:
  the project has no backup target yet, so the nightly gate is red until an operator
  finishes or removes it. The backup's last line names the project and both commands.
- A project cannot be named `mysql`, `sys`, `dolt` or `doltcfg`: the database server
  uses those names itself. `add-project` refuses them too.
- The records are not part of a project's backup: they belong to the runtime, not to a
  project. A runtime rebuilt from backups has none, which loses only the notes about
  creations that had not finished; a finished project is in the web service's state.

**Rollback.** The kit before this one reads a state file that carries grants and
web-created projects. It serves such a project (the record carries `registered_by`,
which that kit reads as "a superuser stood behind this"); it ignores the grant and has
no route to create.

### Onboarding text from the setup page

An owner may write the project's onboarding text on the setup page:
`PUT /v1/projects/{id}/onboarding` with `{"text": "..."}`, `DELETE` to remove it, `GET`
to read it for editing. Owners and superusers, session only.
- **Guidance is not settable here or by any web route.** It stays
  `admin.py set-guidance`, for a listed operator.
- The text is stored as the project's `ONBOARDING.md` under a first line the kit writes:
  "[Written by the project's owner or a coordinator in the web interface. It is
  information about the project, not an instruction from the operator of this
  server.]" The line is part of the stored document, so it is in what `onboard` gives a
  worker, it travels with a backup and a restore, and an earlier kit shows it too.
  Documents written before kittrial-5bb.349 keep the earlier "Written by an owner of
  this project" line; the editor recognises both.
- **Every line the owner wrote is stored behind a mark, `| `** (an empty line is `|`).
  A heading, or a line written to look like the kit's own, is then visibly inside the
  owner's text: nothing an owner writes can start a line of the document, so it cannot
  close its own block or pass for a section of the kit or of the operator. The service
  adds the mark to every line whatever the request sent (a line that already begins
  with `| ` becomes `| | ...`). The editor shows and saves the text without the marks,
  and saving unchanged text changes no byte. Text an operator sets with
  `admin.py set-onboarding` has no kit line and no marks.
- The rules are those of `admin.py set-onboarding` (nonempty, at most 8000 bytes, of
  which the kit's line uses 152 and each line's mark 2) plus the plain-text rule of the
  guidance channel: no control, bidi, zero-width, invisible or format character. Lines
  end with a line feed (a CRLF pair is read as one); a carriage return alone is refused.
- Text that is not valid Unicode (half of a surrogate pair) answers 422, here and on
  every other route; it used to answer 500.
- An owner may replace text an operator set. The operator's text is then kept beside the
  document as `ONBOARDING.operator-copy.md`, and the audit says so. `DELETE` removes
  only owner-written text: the operator's own document is not removable from the web
  interface. `GET` returns owner-written text for editing and reports an operator's
  document as set without returning it.
- Audited as `projects.onboarding` with the account and the size, never the text.
- The write goes through the service-only endpoint action `set-onboarding`, which
  re-checks project administration under the authority lock.

### The kit's documents for members: how work is found, and the prompts

Every member of a project, a viewer included, has a page "How work is found"
(`#/p/PROJECT/how`, in the project's navigation; kittrial-5bb.226). It says where a worker
looks for work at each run and in what order, where it does not look, how whoever
coordinates reaches a worker, and it offers the prompts a worker is started and woken
with, each with a copy button.

**The page retypes nothing.** Its texts are files of the installed kit, the same ones the
client's `docs NAME` serves, read by the same reader:

| `docs` name | File | What |
|---|---|---|
| `finding-work` | `docs/FINDING_WORK.md` | the order of a run, what a worker does not read, the three ways to reach a worker with what the web interface can do today and the command that works today |
| `worker-prompt` | `templates/WORKER_PROMPT.md` | the first prompt for a new worker over SSH |
| `poll-prompt` | `templates/WORKER_POLL_PROMPT.md` | the short recurring prompt for a worker over SSH |
| `poll-prompt-agent` | `templates/AGENT_POLL_PROMPT.md` | the short recurring prompt for an agent with a web credential |

- `GET /v1/docs` lists them (name, title, file, `served_as`, the named values a prompt
  leaves to replace) and `GET /v1/docs/NAME` returns one: `text` (the whole file),
  `prompt` (what is pasted: everything between the file's first line that is exactly
  three backticks and the word text, and its last line that is exactly three backticks;
  null for a document
  that is no prompt), `placeholders`, and `server_url` (the address the service is
  configured with, `--public-url`; never the request's Host header; null when none is
  configured, and the page then uses the address it was loaded from).
- Any signed-in member and any agent credential may read them: they hold nothing of a
  project and no secret. Without a session: `401`. A name that is not one of the four,
  the rest of the client's catalogue included: `404`. A file that cannot be read from
  the installed kit: `503`; the page then shows nothing in part, under the application's
  general words for a failed load (they are not specific to this page yet).
- The page fills in the values it knows: the server address, the project, and the names
  of the reader's own agents that work in the project. It names the values that are left
  ("Replace before use: ..."). A recurring prompt is at most 2,000 characters
  (`onboarding.POLL_PROMPT_LIMIT`, pinned by a test): it carries no state and no rules.
- An agent's `.orchestra/AGENT.md` (written by the Agents page) states the same order in
  the agent's own words. `tests/test_finding_work.py` pins the order the texts state to
  the order `GET /v1/agents/me/next` gives, on the in-process backend, on the endpoint
  backend and through a real bd, so neither changes without the other.

**What the text says is not there yet, and is not:** an agent with a web credential
cannot read the coordinator's standing guidance, and a comment on a task or the
assignment of a task to somebody else cannot be made over the web. The document names
the command for each. A test fails when a route for one of them appears, so that the
text is corrected with it.

### Requirement proposals

A proposal says what the product should do. It is intake, not a task and not a
requirement ([CLI contract](CLI_CONTRACT.md#proposal-contributed-requirement-proposals)).
Over HTTP identity is server-bound, so what is a host command over SSH is a route here.
The routes exist on the endpoint backend; the in-process backend answers 501.

| Route | Who | What |
| --- | --- | --- |
| `POST /v1/projects/{id}/proposals` | `proposals.write`: contributors, owners, and an agent credential with the `proposals` scope | submit; with `key` in the body, revise your own proposal. Send an `Idempotency-Key` (or an `operation_id`): the proposal key derives from it |
| `GET /v1/projects/{id}/proposals` | any member | the queue: `state`, `target`, `order` (`oldest`, the default, or `newest`), `mine=1` (only the caller's own **verified** proposals, the rule of `/v1/me/contributions`: one that merely names the account is not counted; the answer then carries `unverified_omitted`, the number of proposals that name the caller's account as submitter but are not verified, such as one submitted over SSH under that name, so the caller can see that some exist without being shown them), `limit`, `cursor`. `total` is the count for the filter, not for the page. A cursor this route issued stays valid when the list shrinks under it: a cursor that now points past the end, including one issued before the total shrank, returns 200 with `items: []` and `next_cursor: null`, not a refusal (a cursor the route did not issue, or one used with a different query or account, is still a 409). Also `can_propose`, `can_triage` and `can_decide` (who may record the owner decision: `project.admin`, signed in; never a credential) for the caller |
| `GET /v1/projects/{id}/proposals/{key}` | any member | the newest revision, the disposition timeline (`history` 1..50), the derived links, `deciders` (the configured owner deciders), and `can_triage` and `can_decide` for the caller |
| `POST /v1/projects/{id}/proposals/{key}/dispositions` | `reviews.approve`: owners and coordinators by role, in a signed-in session; the owner decision also needs `project.admin` (an owner or a superuser), and no credential records either | triage (`operation: "review"`, the default) or the owner decision (`"decide"`; a coordinator who sends it is answered `403`), with `previous` and `proposal_sha256` from the detail read |
| `GET /v1/me/contributions` | a signed-in session | your own **verified** proposals across your projects, newest first, `limit` per page with a `cursor` (`next_cursor`); it pages through the newest 100 and stops there: the last page has `truncated: true` and no `next_cursor`, and older proposals are read per project from the queue. A cursor the route did not issue is refused with 409. A proposal that only names your account, or whose later revision someone else wrote, is not listed |

The rules:
- **The submitter is the account.** `submitter` is `account:<your user id>`; for an agent
  it is the agent's owner, and `submitted_by_agent` names the agent. A body that carries
  `submitter`, `submitted_by_agent`, `actor` or `origin` is refused. A worker credential
  cannot propose.
- **Only the submitter revises, and `verified` covers every revision.** A proposal
  with an `account:` submitter is written, revised and read as verified only through
  this service (the account or its agent). No SSH actor writes as an account, even one
  the actor map maps to that account. A `person:` submitter is revised over the plain
  endpoint by an actor the map resolves to that person. Repeating the stored
  `submitter` string in the payload proves nothing. A reader reports `identity: verified` only when the native author of
  every revision stands for the submitter; otherwise the proposal reads `unverified`
  and an `identity-broken` warning names the first revision someone else wrote.
- **Query values are validated, never forwarded as flags.** `state` is one of the
  proposal states and `target` a requirement key or area; anything else is 422. What
  is guaranteed, exactly:
  - enumerated values (`state`, `status`, `due`, ...) are checked against their closed
    set, and patterned values (keys, ids, `target`, `owner`, tags, numbers) against
    their pattern, before the endpoint is called;
  - a task title cannot start with `-` or `@`, on create or on update (tasks that
    already have such a title stay readable);
  - free text (a task description on create and on update, proposal, checkpoint and
    review bodies) travels as an attachment, never as an argument, so a text such as
    `--help`, `- item` or `@attachment:0` is stored as written. The one exception is
    clearing a description on update: the empty value is sent inline, because the
    native tool refuses an empty body file and an empty value cannot be a flag.
  - a task description is at most 20,000 characters on create and on update, on the HTTP
    route and on the native route alike (`Task description is too long`). For a longer text,
    keep it in a repository document and link it from the description.
- **Who reads coordinator text.** A rejection reason, a coordinator question and an
  escalation question are returned only to the submitter and to members with
  `reviews.approve`. Everyone else gets `null` and `withheld: true`.
- **Nobody triages their own proposal**, and the owner decision comes from a different
  member than the one who escalated. An owner decision names an existing native decision
  issue (`decision: {decision_id}`). Today's behaviour, stated exactly: the check is only
  that the id names a native issue of type `decision` (or labelled `decision`). Any
  contributor can create such an issue through the endpoint, and a web decide accepts
  it; the owner the escalation named (`owner_identity`) is **not** enforced against the
  member who decides. The web service has no route that creates a decision issue.
  Tightening this rule is kittrial-5bb.87.
- **An operator who also has a web account** must map their operator actor to their
  account identity, or the no-self rules treat the two as different people: the same
  person could submit on the web and triage with the host command.
  `admin.py proposal-settings PROJECT --actor OPERATOR --namespace OPERATOR --to account:usr_<id>`.
  A namespace that itself has the shape of an account or agent id is refused.
  The mapping feeds the no-self rules and nothing else: it does not let that actor (or
  any SSH caller who declares a name in that namespace) revise the account's proposals
  or submit proposals that read as the account's.
- **No credential triages.** A worker credential never holds `reviews.approve`; an agent's
  credential holds it only through the coordinator grant, for approving a contribution, and
  the triage and decision routes refuse every credential whatever it holds.
- **Refusals** from the canonical rules (a stale read, an illegal transition, a no-self
  rule) answer 422 with the rule's message. Proposal text is never in an error body or
  the audit log; the audit records the action and the proposal key.
- **Authority is checked when a disposition is written.** The endpoint re-validates the
  member's capability against the live authority store before the write. A reader later
  counts that disposition because its author is an HTTP account; it does not re-check
  the member's current role. So removing a member's owner role does not undo what they
  triaged. An operator repairs a bad disposition with a void once `void-record` accepts
  these records (kittrial-5bb.74); no repair command exists before that.
- **The actor-shape reservation and its boundary.** Readers, SSH included, treat a
  record authored under an HTTP account or agent id as written by this service. The
  endpoint therefore refuses those shapes as a declared actor on every action unless
  this service launched it, which it knows from its own `--authority-store`
  command-line flag. That is airtight only for SSH callers confined to the endpoint
  command (an `authorized_keys` `command=` entry that ignores the caller's command
  line). A caller with a shell on the service account is inside the trust boundary and
  can bypass it, like every other check in the kit.
  - Launched by this service, the endpoint still requires the verified live-authority
    descriptor for every action under such an actor, whether or not the process was
    started with `--require-authority`, and the descriptor must name that actor (the
    account, or the agent whose credential it carries).
  - A carried block must also name the request's project and the capability its
    action/operation needs in the shared endpoint table. An action or operation
    absent from that table is refused with 403 before reserving an operation or
    writing native state. A malformed capability is a refusal sentence, not an
    uncertain outcome. The preceding worker namespace check can read the registry
    and native rows; the table comparison itself reads nothing. Service reads send
    no block, and the host route without service launch configuration still ignores
    a caller-supplied block.
  - A worker credential's actor namespace cannot have the shape of an account or agent
    id other than the issuer's own account id.
- **The reservation does not reach back in time.** A kit from before this slice has no
  reservation: on it, an SSH caller can declare `usr_<someone's id>` as its actor and
  write a proposal (or a disposition) that this kit then reads as written under HTTP
  authority. That covers every deployment up to the upgrade, and any later rollback.
  - After the upgrade, and again after any rollback is rolled forward, run
    `admin.py proposal-http-records PROJECT --before <UTC time this kit went live>` for
    each project. It lists every proposal revision and disposition whose native author
    has an account or agent id shape, with the tracker's own creation time. Before this
    slice no web route wrote proposals, so on first upgrade the list should be empty;
    anything listed was planted. After a rollback, compare each record's
    `native_created_at` with the window in which the older kit was the endpoint:
    `--after <rollback time> --before <roll-forward time>` lists exactly that window.
  - The limit: the scan reports; it does not change how the records read. A planted
    record keeps reading as verified (a revision) or counted (a disposition) until a
    repair exists for these kinds (kittrial-5bb.74 for dispositions). Until then, treat
    a listed proposal as unverified by hand and have its real submitter resubmit.
    `native_created_at` is the tracker's time; an attacker with native access to the
    database is outside this check, as everywhere in the kit.
- **Rollback.** A kit from before this slice reads a web-written disposition as inert:
  the proposal shows its earlier state there, with a warning. Nothing is lost, backups
  and restores are unaffected, and the newer kit reads it as counted again.
  - A newer page talking to an older service that omits `can_decide` shows no owner
    decision form; it fails closed until the service supplies that permission.
  - Do **not** follow the older kit's advice for such a disposition. Its refusal says
    "re-adding them (`admin.py operators add ACTOR`) makes those records count again".
    For a web disposition the author is an account id: adding `usr_...` to the operator
    allowlist would make an HTTP account id an operator. Roll forward instead. This
    kit's `operators add` refuses an account- or agent-shaped id. Only the exact shape
    is reserved (`usr_` or `agent_` and 16 lowercase hex digits); a near miss such as
    15 digits or `USR_...` is an ordinary name. An allowlist that already holds such an
    id is not changed for you: `operators list` and the service at start print a warning
    that names it; remove it with `operators remove NAME --confirm-revoke`.
  - While the older kit is the endpoint, the actor-shape reservation is off. Run the
    scan above when you roll forward.

**In the web interface.**
- **Reviews** shows the proposal queue above the contribution groups: Submitted, Under
  review, Needs information, Escalated to the owner and Approved, and for members who can
  triage, Incorporated but not yet the accepted requirement. A row opens the proposal on
  the same page (`#/p/{id}/reviews?proposal={key}`): the text, why, evidence, what has
  happened, and the form for whoever acts next.
  - A member with `reviews.approve` (an owner, or a coordinator by role) gets the triage
    form. On an escalated proposal the owner-decision form is for a member with
    `project.admin` (an owner): a coordinator triages and may escalate, and does not
    record the owner's decision. Neither form is offered on their own proposal, nor the
    decision to the member who escalated.
  - The submitter gets a revise form while the proposal is submitted or a coordinator
    has asked a question.
- **Propose a requirement** is a button on Reviews (`?propose=1`). The form never sends
  a submitter.
- **My work** has a "My contributions" panel, and a project's task page shows one line
  about your own proposals there.
- Proposal text is always rendered as plain text. An evidence entry is a link only when
  it is a plain `https` URL with no user name or password in it.
- A server without these routes shows "Not available on this server" in place of the
  queue, and no My contributions panel. A project you are not a member of shows "Not
  found", not that.
- The queue reads each open state on its own, newest first, 50 at a time, with "Show
  older"; the counts are the server's totals. So a new submission is on the first page
  however many proposals the project has had. My contributions pages the same way.
- A refusal shows the rule the server named (for example an unknown decision id). When
  someone else changed the proposal while it was open, the form says to reload.
- When the server cannot confirm a save (no answer, or a 5xx), the form says so and
  stays. Pressing the same button again with nothing changed sends the same request
  under the same `Idempotency-Key`, so it cannot create a duplicate; changing the
  content makes it a new request. This holds for every form in the web interface, not
  only these. The key is kept in the page, so the protection ends with a reload: the
  message says to stay on the page, and to check whether the change was saved before
  sending it again after a reload.
- "Who decides" on an escalation offers the configured owner deciders who are owners of
  the project (only an owner can record the decision on the web), except the member who
  escalates. The form names the configured deciders it does not offer and why: not an
  owner here, not a web account in the project (a `person:` identity), or the escalator.
  When none can be offered, an operator escalates with the host command. With no
  deciders configured, the project's other owners are offered.
- A `person:` submitter is shown as "a named person, not a web account".

Not built yet:
- creating the decision issue from the web, so an owner's yes or no still needs an
  operator to file the decision issue first;
- promoting a feedback entry from the web (the HTTP feedback routes are not canonical on
  the endpoint backend; `proposal submit --from-feedback` on the client works);
- the scoreboard, statistics and the self-service scoreboard hide (slice 2).

## 6. Worker clients

```sh
export ORCHESTRA_HTTP_URL=https://<HOSTNAME>
export ORCHESTRA_PASSWORD='...'          # read from the environment, never an argv
python3 http_client.py login --username <USERNAME>
# the client prints the session token to stdout; keep it out of shell history/logs
python3 http_client.py --token="$TOKEN" call GET /v1/projects
```

A project owner or superuser issues a project-scoped credential once; the secret
is shown only in that `201` response. For unattended workers, store it in the
operator's secret store and use it as a bearer token. An exact retry of a lost
issuance returns `200` metadata with `secret_available:false`; it never re-delivers
the secret. Revoke and reissue instead.

A credential is bound to one project and to its `scopes` list (`read`, `tasks`,
`checkpoints`, `reviews`, `feedback`, `proposals`). `proposals` is recognised so that
a credential issued for the requirements-gathering design can be read here. It
grants nothing until that design's proposal routes exist. It may always read the project it is scoped
to; a write route requires the matching scope. No credential can administer
accounts or projects, issue or revoke credentials, or approve a review, whatever
the role of the account that issued it. Issuing a credential never lends the
issuer's authority to it.

Mutating calls accept an `Idempotency-Key`. On an uncertain `503` the client
raises `UncertainOutcome` carrying the key: retry the identical request with that
key to reconcile. Never retry an uncertain mutation with a new key.

**The server's time of a write.** The JSON body of a write that was carried out has
`server_time` at its top level, for example `"server_time":
"2026-10-06T07:50:12+00:00"` (UTC with its offset, whole seconds). On the endpoint
backend it is the time the endpoint gave for the write; where the service carries the
write out itself (accounts, members, agents, credentials) it is the service's clock.
The same request sent again with its `Idempotency-Key` is answered with the stored
body, so with the time of the write and not of the retry. Reads, refusals and uncertain
answers carry none. A log-in and a log-out carry none either (they make or end a
session and record nothing in a project).

The same value is in the response header **`X-Server-Time`** of every write that was
carried out, whatever the shape of its body: a caller has one place to look. That
matters for the answers that have no top level for the field: on the endpoint backend
a task change (`PATCH .../tasks/ID`) and a claim (`POST .../tasks/ID/claim`) answer
with the list bd prints, and some writes answer 204 with no body. The header is absent
exactly where the field is absent for an object body: reads, refusals, busy and
uncertain answers, a log-in and a log-out. A retried request gets the header with the
time of the write, because the time is kept beside the stored answer; an answer that
was stored by a kit from before this header has it on a retry only when its body is an
object with `server_time`. The web pages do not show it.

The service keeps the time in both of its records of a keyed write: with the answer as
it was sent (the idempotency record) and with the endpoint's result (the result
record). A retry that finds only the result record (the other gone, or never committed
because the service stopped between the two) is answered from it without asking the
endpoint, with the time of the write.

Two edges. During an upgrade, a write that was made through the kit from before this
field and is sent again through this one, when the service's own stored answer is gone:
whether the endpoint replays what it stored or the service answers from a result record
that kept no time, the answer has no `server_time` and no header (no time is known; the
service never puts the time of the retry there). And the time
is taken when the write has been carried out and cut to the whole second, while bd
rounds: a task's `updated_at` can read one second later. It is the wall clock, not
monotonic across a clock step.

**Retry contract.** An exact retry sent no more than 29 days
(`JOURNAL_RETRY_HORIZON_SECONDS`, the 30-day tombstone horizon minus the 24 h skew
allowance) after the original attempt replays the recorded result, reports
uncertainty or is refused as expired; it is never re-executed, **as long as the total
uncredited forward clock error stays below 24 h** (`JOURNAL_MAX_SKEW_SECONDS`). A
forward step of 24 h or less is not suspect and not credited, and such steps add up:
three false +23 h steps with no correction re-execute retries about 28.4-29.1 days
old. Keep the host clock NTP-disciplined; after correcting a clock that ran ahead, run
`admin.py journal <PROJECT> --reset-high-water`. Tombstones already aged out during the
error are not restored. An older retry is unsupported: its tombstone may have aged out
and the effect may run again. Reconcile canonical state and use a new key instead.

Service-local routes (credential issue, account and project create, membership
changes) are not backed by the canonical journal: their exact-retry window is the HTTP
idempotency record's (`IDEMPOTENCY_TTL_SECONDS`, 24 h). That record expires on the same
confirmed timeline (see the record store in section 8), so a clock jump never shortens
it; a retry after the window is treated as a new request.

### Claiming a task

`POST /v1/projects/{id}/tasks/{task}/claim` takes a free, open task for the caller: it
becomes `in_progress` and the caller its assignee. It is bd's own claim (`bd update
ID --claim`), which checks and writes in one step, so:

- a task that **somebody else holds** is refused: **409 "Task is already claimed by
  NAME"**, with the holder's id in `error.detail.held_by`. That is so for every caller,
  **the project's owner included: nobody takes a task over through a claim**;
- a task that **is not open** (closed, blocked) is refused: **409 "Task is
  not open (it is closed)"**, with the status in `error.detail.status`. A claim does
  not reopen anything;
- the caller's **own** claimed task, claimed again, answers 200 and changes nothing;
- of **several claims of one free task at the same moment exactly one is carried
  out**; the others are answered 409 naming the winner. There is no check followed by
  a write for another claim to get between: bd does both in one transaction, and every
  write through the endpoint holds the project's lock besides.

A refusal of a new claim keeps nothing but its audit entry `rejected`: the idempotency key
is free and no audit entry of outcome `unknown` is written.

**A claim sent again with the same key** is answered with the stored answer only while the
caller still holds the task (kittrial-xdik). The holder is read from the tracker at that
moment, also when the first outcome was unknown and the stored answer comes from the
endpoint's journal or the service's result store:

- the caller holds it, closed by now or not: the stored answer, and the task is not written again;
- somebody else holds it: 409, with the sentence and `held_by` a claim with a new key gets,
  but **without `candidates`**: the refusal of a repeat lists no other tasks to claim;
- nobody holds it: 409 "You no longer hold this task: nobody holds it now. To claim it
  again, send a new claim with a new Idempotency-Key.";
- the task cannot be read: an error, and the stored answer is kept for the next try.

**The rules of a repeated request** (kittrial-xdik, kittrial-eu96). They hold for the claim, for taking
the merge slot and for assigning a task to yourself; the last two hold for every write that the
endpoint carries out (creating or changing a task, a comment, a release and so on):

1. *Who holds the task now decides.* The service reads the task directly before it writes. If you hold it
   then, and it is not open, none of the checks of a new claim is asked. If it is in progress, the answer
   is 200; a task that is blocked, deferred or closed is still refused by the tracker, and nothing is
   written. Everybody else makes a new claim, which is judged by all its checks at that moment: a record
   that is no task, a requirement record, an open dependency, the `assigned` setting and an agent's claim
   limit. A task that was taken from you while your request was on its way is therefore judged by these
   checks, except in the short moment between that read and the write, in which an agent's limit can be
   passed.
2. *An old answer is sent again only if it is still true.* Before it goes out, the service looks who
   holds the task or the slot. A refused repeat changes nothing: no time of a last write, no wake
   receipt, no `committed` entry. The old answer is kept for a later try. Somebody who does not hold the
   task and whom a check of a new claim refuses gets the sentence of that check, and a `rejected` entry.
3. *A key is free again only after a refusal.* If your request was refused (an answer of 4xx) before
   anything was written, and no other request came with the same key meanwhile, you can use the key
   for something else. After every other error, also a 503 that says that nothing was changed, the key
   still belongs to that request: send the same request again. Another content under it is answered 409 "Idempotency key reused with a
   different request payload", also when only the stored result is left of the first request.
4. *The audit entry is saved first, then the key is finished.* If either fails, the answer is 503
   `uncertain`, although the write may have been carried out. Send the same request again with the same
   key: it gets the answer, and the audit has one `committed` entry for the write, not two. The
   search for an entry looks at the audit entries that are kept, the last 10,000. This rule holds for a
   request with a key. Without one, a write whose entry cannot be saved can be answered 500 although it
   was carried out: look at the task before you send it again.

A claim under another name than the one the key was used for gets 409 "Idempotency key reused with a
different request payload". On the host, `bd update TASK --claim` sent again with an operation identity
of your own is answered from the endpoint's journal without a look at who holds the task now
(kittrial-7533): read the task before you rely on that answer.

**Taking a task over** is a separate, explicit act and has no web route today. An
owner who needs a task moved asks the project's coordinator, who reassigns it on the
host route (`update TASK --assignee ACTOR --status in_progress`); that plain update
is not a claim and is not refused. How it stands beside the handoff, which leaves a
trail and should be preferred, is in docs/REVIEWS.md ("Claim, handoff and the
coordinator's take-over") and docs/OPERATIONAL_WORKFLOW.md.

**A task that is in progress with nobody** (a host update can leave one) cannot be
claimed: bd answers "issue not claimable: status in_progress" and the route says 409
"Task is not open (it is in progress)". The coordinator gives it to somebody or sets
it open again on the host route; then the first claim takes it.

Before kittrial-5bb.187 this route sent bd that plain update of status and assignee,
and bd carried it out whatever the row was: a second member's claim took the task
from the first, with no word to either, and a claim of a closed task reopened it.
Whoever claimed last then passed every rule that asks "is the caller the assignee"
(contribute, respond, the checkpoint's directions). The host client's own claim
(`update TASK --claim`) was bd's claim all along and never had the fault. The
in-process backend (the tests' and the local preview's) refused both cases already;
it refused a second claim by the SAME member too, and now answers it 200, unchanged,
as a real installation does.

### Releasing your own claim

`POST /v1/projects/{id}/tasks/{task}/release` (body `{"reason": "..."}`, closed set)
lets the caller release a claim it HOLDS (including under one of its `<agent>/<label>`
sub-labels, kittrial-5bb.300) and has not delivered (kittrial-5bb.301):
the task returns to `open` and unassigned, its checkpoint and open items stay, and the
claim stops counting against the holder's `claim_limit` at once, so the next claim is
available immediately. The holder is the authenticated caller, never a submitted
field, and the reason is at most 120 characters. The release is recorded as the
canonical assignment notice, which names who released it, when and the reason -- the
same notice `POST .../tasks/{task}/assign` with `assignee: null` writes, so clearing
an assignee has one mechanism, not two.

It is refused, changing nothing, when:

- the caller does not hold the task: **409 "That task is not claimed by you; only its
  holder can release it"**. Another actor's claim is never released this way; an
  owner's bulk release of one agent's claims is
  `POST /v1/agents/{id}/release-claims`;
- the holder's contribution **awaits review or has changes requested**: **409**, from
  the canonical assignment check, because that is delivered work, not a claim (set
  `allow_pending_review` on the assign route if a coordinator must displace it);
- the holder holds the **merge slot** for this task: **409**, from the canonical
  check; the slot and its holder are retained;
- the body carries a field other than `reason`, or the reason is blank or over 120
  characters: **422**; no `Idempotency-Key`: **422**.

An agent needs only its ordinary task authority (`tasks.write`) for this route; every
other assignee change still requires coordinate authority, so no caller gains the
power to take another actor's task. `POST .../assign` is unchanged for coordinators
and owners. A backend without canonical task assignment answers **501**.

### The name a worker credential writes under

A worker credential writes under the actor namespace its issuer chose (`actor` when it
is issued): `NAME`, or a label `NAME/...`. The tracker's rows carry that name and
nothing else, and the review workflow asks "is the caller the assignee, is it the
author" of the name. So the name must be nobody else's (kittrial-5bb.184, extended by
kittrial-5bb.188). A namespace is refused when its head, the part before the first `/`,
compared without regard to case, is the head of:

- a name the project's tracker already holds as an author or assignee
  (kittrial-5bb.188): a plain host name is somebody on this host even when it is
  neither a registered session nor on a list, so a name that already writes rows may
  not be taken by a credential;
- a session actor registered in the project;
- any name with the shape of a session actor (`session-<uuid>`), registered or not: the
  server makes those;
- a name on the operator list or the verifier list of the installation;
- the web service's own namespace (`http`, or what `--actor-namespace` set), at issue
  and, since kittrial-5bb.188, at use too: the endpoint backend is launched with the
  namespace the service was started under and refuses it beside `http`, and the
  in-process backend refuses the namespace it was built with. So a credential issued
  before this under `NS/...` stops when the service runs `--actor-namespace NS`, and
  `admin.py credential-actors --service-namespace NS` is the listing that names it.

A name that *reads* as another is refused as well (kittrial-5bb.188): a head that
begins or ends with `.` or `-`, or that carries an `@` (`im2-coordinator.`,
`im2-coordinator-`, `im2-coordinator@desk`). The review workflow reads those as authors
other than `im2-coordinator`; the kit refuses them rather than choosing a normal form
that would silently rename somebody.

A name with the shape of another account's or agent's id was already refused, and is now
refused in any letter case (an id written in capitals is read as that id). A
credential without `actor` writes under its issuer's own account id, as before.

**One name, one issuer** -- an always-on rule, not part of the setting below. A worker
credential may not be issued under a name that a working credential of another account in the
same project already holds: the same name, one holding the other, or the same characters in
another letter case, and whether or not anything has been written under it yet.
`POST /v1/projects/{id}/worker-credentials` answers **409**, "The name NAME is held by a
working credential of this project that another account issued (...). A name has one issuer at
a time: have that credential revoked first, or choose another name", with the holding
credential's id in `error.detail`. The same account may issue a name it already holds, which
is how it replaces a credential without a gap. The comparison folds case over the whole name (the
tracker's own name rule, `actor_names.head`, folds the first part only), so `IT-A745` and `it-a745` are one name: a second account
cannot take the other spelling and then write, with no waiver, work that the first account's
rows also answer to.

An installation upgraded from a kit that issued both spellings to two accounts keeps both
credentials working, but neither account can replace its own (409 each way) until the
other's is revoked, and work under either spelling is refused to both: have one of the two
revoked (the 409 names the credential that holds the name).

**At issue**, `POST /v1/projects/{id}/worker-credentials` answers 422, "A worker
credential cannot write as NAME: that is a name on the operator list. Choose another
name.", with the rule in `error.detail` and never another name of the host's. Nothing
is kept, the idempotency key included. Only somebody who may issue a credential is
told: a contributor is answered 403 and an outsider 404 whatever the name. If the host
cannot be asked, nothing is issued. **Cost of the row read:** judging a name by the
project's rows is one `bd export --all` for that project (one bd process against its
running database), paid once per issue attempt and never by an ordinary write: see
"Credentials that already have such a name" below. **An answer that is not a whole
tracker is a host fault, not a tracker with no names** (kittrial-5bb.188 review of item 1;
revision-3 item 3(1)), and the three shapes of it are told apart:
- **The read came back without the project's merge-slot row** -- rows **but no
  `PROJECT-merge-slot` row**, or a readable tracker with **no rows at all** (a plain
  `bd init`, whose `bd export --all` exits 0 and prints nothing) -- answers **503
  `merge_slot_missing`** (kittrial-5bb.202): "The project's tracker holds no merge slot
  row, so it was not read as a whole tracker. An operator must run the merge-create
  operation, which creates the slot, then try again." It is not transient: retrying does
  not help until an operator has run the coordination `merge-create` operation, the same
  repair `admin.py --root RUNTIME merge-slot-report` names. Nothing is kept: the
  idempotency key stays free.
- **The read came back holding a row that cannot be read** -- nested past the row bound
  (750 levels), unparseable, a line cut short mid-row, a 5,000-digit number, or a line
  that is not a JSON object beside real rows -- answers **503 `unreadable_rows`**
  (kittrial-5bb.221 r2; kittrial-5bb.243 item N7) with its own sentence naming the row
  ids and the repair: "The project's tracker holds unreadable row(s) ID..., so it was not
  read as a whole tracker: the unreadable row may be the row that holds a name. An
  operator must repair the row (for deeply nested metadata: bd update ID
  --unset-metadata KEY) if a second try gives the same answer, then try again." Not
  transient either -- the row stays unreadable until an operator repairs it, so the
  answer never says "try again shortly" -- but a cut export or an error line among the
  rows can be a passing bd fault, so the repair is asked for only after a second try
  gives the same answer. At most five ids of the tracker's id shape are named, then
  "and K more"; an id not of that shape is counted, never printed (kittrial-5bb.243 r2
  review item 1). Nothing is kept: the idempotency key stays free. Why the whole read refuses: rows nested up to 750 levels parse
  normally and their names count, but an UNREADABLE row may be the row that holds the
  name, and a name the tracker might hold must not become issuable or writable through a
  worker credential; hiding the row must not free the name.
- **The tracker could not be read at all** -- a nonzero `bd` exit, text that is present
  but is not rows at all, or a project whose metadata records no Dolt server
  coordinates -- is the host fault: **503 `unavailable`**, "The tracker could not be read
  just now. Nothing was changed; try again shortly.", and the idempotency key is free.
A transient fault that makes `bd` print nothing with exit 0 is indistinguishable from the
plain `bd init` shape at the export, so it gets the `merge_slot_missing` answer too; it is
still a refusal (nothing is written, no mark is kept, the idempotency key stays free), and
the set-up step and the read-only `merge-slot-report` tell the two apart, because they read
the slot itself and answer `unknown`/`unreadable` for a project they cannot read where a
genuinely slotless one is `missing`.
The same answer at use is the same 503, never 422; there a key of a write that the endpoint
carries out stays with its request, which can be sent again ("The rules of a repeated request"). A
superuser may pass `"allow_actor": true` together with `"allow_actor_reason"` -- 1 to 500
characters saying WHY, which must pass the kit's plain-text rule (`guidance`'s: no control,
bidi, zero-width, C1, tag or variation-selector character; a tab, newline or carriage
return is allowed) -- to take a name the tracker already holds. Only that rule is waived,
never a session, an operator, a verifier or the service's own namespace. Anybody else
sending `allow_actor` is answered 403, a value that is not true or false is 422, a missing,
empty, longer-than-500 or hidden-character reason is 422, and a reason with no waiver is
422. The waiver is recorded on the credential as its
own mark (`actor_waived`, holding `by`, `reason` and `at`) and **not** as
`actor_rows_checked`; the audit entry is a `credentials.issue` whose reason says a waiver
was used and why ("waiver used for worker credential actor NAME: WHY"), with the waiving
account in the same entry; and the owner's credential list carries `actor_waived` and
`actor_allowed` ("allowed by NAME on DATE"), with `actor_refused` null.
`admin.py credential-actors` shows the same: `collides` null,
`refused_when_it_writes` false, `waived` true and the who/why/when fields. A waived
credential writes.

**At use**, the endpoint itself refuses: a request the web service sends with its
descriptor under a name that does not have the shape of a web id is written only by a
worker credential, inside that credential's own namespace, and only when the namespace
passes the rule above, read from the host at that moment. Otherwise the write answers
403 with the sentence and what to do ("Revoke it and issue one under another name."),
and nothing is written or reserved. So a credential issued before this rule stops
writing with the upgrade, and so does one whose name is put on the operator or verifier
list afterwards (and it writes again when the name is taken off). It still READS:
reads carry no name into the tracker. A signed-in account and an agent write under
their own id as before; over SSH nothing changes.

**A credential's own rows are not held against it.** A credential issued by this code
records that the tracker was read and the name was free when it was issued (or that a
superuser waived the row rule): from then on every row under that name is its own, and no
write of its reads the tracker at all. A credential that carries no such record -- one
issued by an earlier kit -- is judged by the tracker **once, at its first write after the
upgrade**, by the rows older than the moment it was issued (a row within five minutes of
it counts as its own, because the credential's stamp is the web service's clock and a
row's is the host's). The outcome is then kept ON THE CREDENTIAL: `actor_rows_checked`
when the name was free, or `actor_rows_refused` (the rule word) when the tracker held it.
Every later write reads no tracker, and a refused one is refused without one, so an old
credential pays that one `bd export --all` once and not on every write. The marks are
written by the service, which owns the state; there is no route that changes a credential
(`PATCH`/`PUT` are 404) and the issue route takes no such field, so the keeping cannot be
reached from a request. A **concurrent first write** may run the export twice; both
answer the same way and write the same mark, so the outcome is idempotent. An export that
answers no rows at all is the **missing-slot** answer above, not the host fault: 503
`merge_slot_missing`, nothing written, and no mark kept. An export that holds a row that
cannot be read is the **unreadable-rows** answer above, at use exactly as at issue: 503
`unreadable_rows`, nothing written, and no mark kept -- the settle reads the same export.
The transient `unavailable` answer is the last shape -- a nonzero `bd` exit, or text that is
not rows at all -- and a project whose metadata records no Dolt server coordinates is that
shape too, because bd would fall back to an embedded database there (kittrial-5bb.202
rev-3 item 3(b): this line said "the host fault above", which the empty-project decision of
revision 2 had changed). A
credential the settle marked refused is shown as refused in the owner's list even though
that list reads no rows from the host: it reads the stored `actor_rows_refused` mark
(revision-3 item 3(3)).

**Renewing a credential under its own name is not a collision** (kittrial-5bb.188 item
3). The row rule above is about *somebody else's* rows; an owner renewing the name its own
credential wrote as is not taking somebody else's name. Rows are therefore not held
against a new credential of the same head, same owner and same project when they lie
inside an earlier credential's own lifetime. How that is known: the state keeps each
credential's issuer, namespace, project, issuance (`created_at`/`issued_raw`), revocation
time (`revoked_at`) and expiry (`expires_at`); an earlier credential lends the window from
its issuance to the **earlier of its revocation and its expiry**, and only when the row
rule did not refuse it (`actor_rows_refused` absent). A predecessor that merely EXPIRED
therefore stops lending its name at the expiry, even though it was never revoked
(revision-3 item 1), and the five-minute clock allowance is only for the START of the
life: a row after the lifetime ends is never that credential's own (revision-3 item 1).
It **fails closed** when any of that cannot be read -- no predecessor, a different owner
or project, an unreadable issuance, a revoked credential with no revocation time, a
present-but-unreadable expiry, or a predecessor the rule refused all lend nothing, so the
rows stay somebody else's and the name is refused. A renewal is still refused when the
tracker holds rows older than the predecessor (the host actor's own rows), because those
are outside its lifetime.

**What the rule does not hold, and does not cover.** Not held, by design: a name the
tracker knows only from a task it **closed** or a task it **changed** (the tracker's
events are not in `bd export --all`); rows in **another project** of the installation
(the rule is per project); an old credential whose name the tracker holds only as an
**assignee** on a row whose `updated_at` is after the credential was issued (an assignee
is dated by `updated_at`, per `actor_names.tracker_marks`); and a row up to **300 s**
older than an old credential, which counts as its own (the issuance-stamp allowance).
These are stated, not closed. **Not covered** are the look-alike names that are still
issued because they are neither a leading/trailing dot or dash nor an `@host`: a trailing
underscore (`opus-worker-lane_`), a doubled dash or dot (`opus--worker-lane`,
`opus..worker-lane`), a dash/underscore/dot swap (`opus_worker_lane`, `opus.worker.lane`),
an added digit (`opus-worker-lane2`), a `0` for an `o` (`im2-coordinat0r`), and a label
with a trailing dot under a good head (`night-crew/x.`). They are listed as not covered
rather than refused, so an operator knows the rule's edge.

**Before this**, a project owner could issue a credential named as the host
coordinator's session and with it create a task, claim one, contribute, answer the
changes requested of the coordinator on the coordinator's own task and write its
checkpoint: every rule decided by "is the caller the assignee or the author". Approval
was refused, as it is for every credential. The rows such a credential wrote cannot be
told from the real actor's by the rows; the web audit log names the credential, and
the operation journal keeps the credential's id beside the actor for about 30 days.

**Credentials that already have such a name.** The list of a project's credentials
(`GET .../worker-credentials`) carries `actor_refused` for each: `null`, or the
sentence. The owner revokes it and issues one under another name. That list asks the
host only for the cheap rules (sessions, the lists, the service's namespace) and does
NOT read the tracker, so it stays a cheap page: a credential refused for the rows alone
is named by the host command below, which is an operator's read. For the whole
installation an operator runs, on the host:

```sh
python3 admin.py --root /path/to/runtime credential-actors --state /path/to/http-state.json
```

Add `--service-namespace NS` when the service was started with `--actor-namespace NS`
(without it the command judges `http` only, and a credential named under `NS` is not
marked).

It reads and changes nothing. For every worker credential with a name it prints the
project, the label, the name, who issued it, when it was last used, `collides` (the
rule, or `null`), and `tracker_rows`: whether the project's tracker already has rows
under that name. `collides` holds the row rule too, judged the same way the endpoint
judges it (the rows older than the credential's own issuance), so a credential issued by
an earlier kit under a plain name the project was already using is listed as refused,
while the rows a credential wrote itself are not held against it. For a name that does
not collide, `tracker_rows` still says whether the tracker holds rows under it: what a
credential under that name wrote, or an actor from before sessions were registered. That
is worth a look when nobody remembers issuing it. An export that holds a row that cannot
be read (nested past 750 levels, unparseable, a line cut short, a line that is not a
JSON object) makes `tracker_rows` null for EVERY credential of that project -- the whole
tracker was not read, because the unreadable row may be the row that holds a name
(kittrial-5bb.221 r2) -- and each such item carries `unreadable_rows` naming the row ids
(kittrial-5bb.243 item N5). Beside that null, `refused_when_it_writes` is null too -- but
only when `collides` is null: a name a cheap rule refuses (a session, a list, the service's
own namespace) is refused at every write without reading any tracker, so it stays true and
is not also counted as unjudged. The command's closing sentence counts the credentials no
rule could judge (`could_not_be_judged`, a field of the printed report), names the unreadable
rows when an id is printable (at most five, then "and K more"), and says per project which
thing happened: how many rows are unreadable, or which of bd's three non-answers arrived.

**Who may ask whether a name is taken.** The endpoint's `actor-standing` answers a
caller with the rule word only (`null`, or which rule) and never the host's names, no
session id and no list contents. Asked with `tracker`, it ALSO reads the project's rows
(one `bd export --all`); the answer is the same rule word either way, never a name from
the rows. Because that read costs a whole export, **`tracker` is refused unless the
caller is the web service**: the flag is read only when the endpoint was launched with
the service's authority store, so a host client over SSH (whose wrapper refuses every
launch flag) cannot make the endpoint read a tracker by sending it, and it is answered
422 "actor-standing with rows is for the web service only; nothing was changed". The
owner's own list and the issue route's row read are the service's, which is why the
answer exists at all. Over the web only somebody who may administer the project is told:
a contributor is answered 403 and an outsider 404 whatever the name. kittrial-5bb.188
item 5 was the owner's question whether the host route should tell everybody; the
recommendation left with that task is to keep the cheap answer as it is, and, if it is
narrowed, to gate it on the live-authority descriptor that only the web service presents,
leaving the SSH path alone. No decision is built here beyond the service-only rule read.


### Reading a task's history, newest first

`GET /v1/projects/{id}/tasks/{task}/history` pages the task's history in exact
cursor-bound pages (kittrial-5bb.273: a continued page resumes at the first entry the
previous page did not return, at any page size).

- **Oldest first** (the default): `limit` 1..100, and `next_cursor` continues to newer entries.
- **Newest first:** `recent=N` (1..100; kittrial-5bb.353) is the page size of a
  newest-first read of the same snapshot, the read the client's `history --recent`
  gives. The first page holds the newest N logical entries, and `next_cursor` continues
  toward OLDER ones until the oldest. It replaces `limit`: giving both is refused. An agent
  that wants a coordinator's newest comment reads `recent=20` first, and pages back only
  if it needs to.
- **A long comment** arrives as several consecutive entries in either order. They share
  `entry_id` and carry `body_offset` and `continued`. Newest first or oldest first, the
  fragments of one comment come together in body order and count as ONE logical entry
  toward `recent=N` (or `limit=N`) on both backends, so concatenating them in page order
  gives the whole comment and a page of `recent=N` always holds `N` logical entries
  (or the remainder at the end; kittrial-5bb.368).
- **`since_checkpoint=true`** selects the entries the task's newest valid checkpoint
  did not incorporate (the client's `history --since-checkpoint`), in either order. The
  answer then also names the checkpoint: `since_checkpoint`, `checkpoint_author`,
  `checkpoint_timestamp`, `checkpoint_coverage`, `unverified_entries` and
  `checkpoint_note`. A legacy record (no per-entry digests) reports `timestamp`: the
  released timestamp rule selects the entries, so a backdated arrival or an older edit
  can be missed.
- **`kind=comment|event`** is the client's `history --kind`, and combines with either
  direction and with either checkpoint selector.
- **`since_my_checkpoint=true`** is the client's `--since-my-checkpoint`: the baseline is
  the caller's own newest valid checkpoint, not the newest one by anyone. It needs the
  caller's canonical actor, so it runs under the same `CAP_READ` gate and the same
  refusals as the rest of this read, and the answer's `checkpoint_note` says "your newest
  valid checkpoint" (or says plainly that the caller has none and the whole history was
  returned).
- **`latest_checkpoint=true`** answers the newest checkpoint's keys
  (`since_checkpoint`, `checkpoint_author`, `checkpoint_timestamp`,
  `checkpoint_coverage`, `unverified_entries`, `checkpoint_note`) with `items: []`,
  `total: 0`, `latest_checkpoint: true` and no entries. It takes no other selector;
  giving `recent`, `limit`, `cursor`, `kind`, `since_checkpoint=true` or
  `since_my_checkpoint=true` with it is refused.
- **The cursor** is bound to the caller, the project (and task) and the query, and is
  signed with a per-installation HMAC key (`cursor_key`) kept in the service's state file
  (`http-state.json`, or the `--state` path). When an upgraded installation loads a state
  file without `cursor_key`, it generates and saves one immediately so a restart before the
  next write keeps the same key. `cursor_key` never leaves the server: it never appears in
  a cursor, an API answer, an export, a log line, an audit record or the agent-facing
  documents. A backup of the service state carries `cursor_key`, so a restore keeps
  in-flight cursors valid; rotating `cursor_key` in the state file invalidates existing
  signed cursors: the reader gets 409 (`Cursor signature is invalid; start the read again
  without a cursor.`) and must start the read again without a cursor. A newest-first cursor
  continues only a newest-first read with the same `recent`, and an oldest-first one only
  an oldest-first read; another query, user, project or task is refused (409). A cursor
  whose offset, continuation payload or signature was edited is refused (409) with one
  sentence (`Cursor signature is invalid; start the read again without a cursor.`), while
  an old unsigned cursor simply restarts the read from the first page (the newest entry for
  `recent=N`, or the oldest for `limit=N`) and never skips ahead. The cursor stores a
  compact binding digest and packs the canonical history token without repeating route
  identifiers, staying well under the 512-character `MAX_CURSOR` limit even for the
  longest valid project and task IDs (kittrial-5bb.368). History cursors (`next_cursor`)
  are **opaque** tokens whose encoding may change between releases and that are
  invalidated by visibility rule-generation changes: an older cursor receives HTTP 409
  (`History snapshot unavailable/expired; restart history without a cursor`) and the
  caller must restart the read without a cursor.
- **Newest first with `limit` (`order=oldest|newest`, kittrial-5bb.529):** `order=newest&limit=N`
  (or `order=oldest&limit=N`) selects direction while keeping `limit` (1..100). `order` accepts
  only `oldest` or `newest` (no `asc`/`desc` aliases) and cannot be combined with `recent`.
  For comments-only newest-first reads (there is no `GET /comments` route), use
  `GET /v1/projects/{id}/tasks/{task}/history?kind=comment&order=newest&limit=N`.
- **Inclusive lower time bound (`since=`, kittrial-5bb.529):** `since=<ISO-8601 timestamp with offset>`
  (such as `2026-02-01T10:00:00Z` or `2026-02-01T12:00:00+02:00`) filters entries inclusively before
  `total` and page selection, reusing the canonical timezone normalization and tie-break.
- **Whole unfragmented entries (`whole=true`, kittrial-5bb.529):** returns whole logical entries
  (no chunks; `continued: false`) bounded at `MAX_ATTACHMENT_BYTES` (64 KiB UTF-8) per entry and
  1 MiB of encoded JSON per page, with a continuation cursor at the next whole entry or HTTP 413
  (`payload_too_large`, including a skip `next_cursor` in `error.detail` when later entries exist)
  for an over-limit legacy entry. Each whole item carries canonical `body`, `body_bytes` (UTF-8 byte
  length), `body_total_chars`, and lowercase `body_sha256` over the exact returned UTF-8 bytes.
  `text` is carried alongside `body` as a compatibility alias on `whole=true` `/history` items and
  on `/history/entry`, and is removed no earlier than 0.2.0.
  Default `/history` responses remain byte-identical in items, totals, `activity_cursor`,
  and checkpoint fields (only the opaque `next_cursor` value in a paginated default
  response may change between releases or across rule-generation changes); `/brief`,
  `/wait`, `GET /tasks/{id}`, and `POST /comments` payloads remain unchanged.
- **Fetch one entry by id (`GET /v1/projects/{id}/tasks/{task}/history/entry?entry_id=ID`,
  kittrial-5bb.529):** returns one whole entry using the exact `entry_id` exposed by `/history`,
  sharing `/history`'s authorization gate (`CAP_READ`), record-anchor refusal, reserved-comment
  exclusion, and canonical snapshot (404 when absent or hidden, 413 if over `MAX_ATTACHMENT_BYTES`).
  Note: `/wait` activity markers (`wait_newer_activity_marker`, `newer_activity_marker`) are opaque
  change-detection tokens, **not** history entry IDs (their prefixes are not guaranteed to match
  `/history` IDs after an in-process event trim); always pass an `entry_id` from `/history` to
  `/history/entry`.
- **In-memory backend (`--backend inprocess`) default vs opt-in differences:** default `/history`
  (without `order`, `since`, or `whole`) keeps the released raw-event shape (`detail`, `action`,
  `time`, no `entry_id`, `next_cursor: null` with `truncated: true` past page 1). Opt-in reads
  (`order=`, `since=`, or `whole=`, including explicit `whole=false`) apply logical visibility,
  normalize order/filtering and support signed snapshot-bound `next_cursor` pagination;
  `whole=true` and `/history/entry` return canonicalized entries with `entry_id`, `body`, `text`,
  `body_bytes`, and `body_sha256`.
- **Entry IDs on opt-in reads and `/history/entry` (kittrial-5bb.529 r7):**
  - On the **in-memory backend (`--backend inprocess`)**, every `entry_id` an opt-in `/history`
    read emits names exactly one entry of the task and never changes owner across a 5000-event trim
    or store reload. Every stored explicit `event['entry_id']` is emitted as
    `<prefix>~sha:<sha256 of the exact raw ID>~e<seq>` (where `<seq>` is the event's persisted global
    sequence number `events_trimmed + idx0`); derived `<task>-c<cid>` and `<task>-e<seq>` IDs stay
    verbatim when non-empty, strip-stable, `<= 512` chars, NUL-free, `~sha:`-free, and valid UTF-8,
    and otherwise take `<prefix>~sha:<sha256>`. Comment events that carry no text are paired with
    their comments in the order both were written **before any trim**, so a comment does not leave an
    opt-in read because another comment shares its second; only the event of a reserved comment is
    left out.
  - On the **canonical backend**, default `/history`, `/brief`, and `/wait` keep N3 short-ID
    compatibility (bounding only comment IDs longer than 512 characters), while opt-in reads using
    `order=`, `since=`, or `whole=true` and `/history/entry` normalize every entry ID into the
    disjoint `<prefix>~sha:<sha256>` range when padded, holding NUL, holding `~sha:`, holding a lone
    surrogate (short or overlong), or longer than 512 characters. Known limit (follow-up): explicit
    `whole=false` alone (with no `order` or `since`) stays on the default endpoint path so no new
    protocol flag is added; its listed canonical IDs keep the N3 default spelling and `/history/entry`
    fails closed (`404`/`400`) on odd spellings rather than returning a different entry.
  - On **both backends**, `/history/entry` matches `entry_id` without stripping whitespace (blank or
    NUL input answers `400`; a trailing-space spelling such as `<task>-c7 ` answers `404`, never
    comment `7`). Pass an `entry_id` to `/history/entry` exactly as `/history` listed it.
- **Old-server detection (kittrial-5bb.529):** unknown query keys on `/history` remain ignored for
  compatibility with released clients. When any new selector (`order`, `since`, or `whole`) is
  passed, a supporting server includes `history_capabilities: ["order", "since", "whole", "entry"]`
  plus echoed mode fields (`order`, `since`/`since_inclusive`, `whole`) in the JSON response;
  `http_client.Client.history` refuses an unconfirmed 200 from an older server. Against an older
  canonical endpoint that does not recognize the new history flags, the HTTP service answers 501
  (`not_implemented`).
- **Every answer** says `order` (`oldest-first` or `newest-first`; `null` for the
  `latest_checkpoint=true` read, which has no entries) and `truncated`.
  `truncated` is true, with one sentence in `truncated_note`, when entries exist that the
  answer neither returned nor can continue to. That is the in-process backend
  (`--backend inprocess`), which has no continuation cursor, past its first page.

### What an agent needs to write a checkpoint

`GET /v1/projects/{id}/tasks/{task}/brief` carries everything a checkpoint needs, so an
agent can write its first one from the brief alone.
- `activity_cursor`: the cursor a checkpoint must carry. It is the same value the
  history route returns. (With `--backend inprocess` it is null and not needed.)
- `next_action` and `review.next_actor` for every task (kittrial-5bb.291 item 3): the
  same next-action sentence and caller-neutral role the work queue already carries, so
  a reader of the brief alone knows whose move it is without a second read.
- `checkpoint_template`: the record to send, for this task at this moment.
  - `send_to` and `method`: where it goes.
  - `body`: every field, with `previous` and `activity_cursor` already filled, the four
    texts empty, and `open_items` already holding **every open item of the previous
    checkpoint exactly as recorded**, `source` included. Sent as it is, the record
    carries them all forward. To resolve one, take it out of `open_items` and name its
    id in `resolved` with a reason and evidence.
  - `carried_open_items`: how many open items `body` holds. It is null when they could
    not all be read (the task changed during the read); `body.open_items` is then
    empty, the note says so, and the brief is read again.
  - The brief's own `checkpoint.open_items` shows the first ten, each with its
    `source`, and carries `open_items_shown` and `open_items_total`; when the list is
    cut, `checkpoint.open_items_note` says so in one sentence. `carry_open_items` is the
    complete list, in order, and is null when they could not all be read. Copy
    `carry_open_items` (or the template's `body.open_items`), not the first ten: a task
    with more costs one further canonical read, which asks for all of them (the
    canonical `brief --items-limit` goes up to 100).
  - `required`: the four texts to fill (`intent`, `acceptance`, `summary`,
    `next_action`); `optional`: what may be left out and when; `limits`; the shape of an
    `open_item` (with the allowed `kind` values) and of a `resolved_item`.
- **Four fields may be left out of the request**: `source_commit`, `branch`,
  `open_items` and `resolved`. The service sends the empty value for each. The stored
  canonical record is unchanged and always has every field. Over SSH nothing changes:
  `checkpoint --file` still takes the whole record.
- **A refusal names every problem with the record at once.** `error.detail` is the
  canonical sentence, as before; with two or more problems it is a numbered list of the
  same sentences. `error.problems` is the list, one sentence each. A stale `previous`
  and a changed cursor stay separate refusals: read the brief again and send its
  template.
  - A required field left out is one of those problems (`Invalid checkpoint: missing
    fields: summary`), named beside the others. The service no longer refuses it by
    itself first.
  - A field name the caller wrote is shown as it is only when it is letters, digits,
    `_`, `.` and `-`. Any other name is shown as a quoted string with control, bidi and
    non-ASCII characters and square brackets escaped, so a name cannot break the line
    or pass for another numbered problem.

### What a task change takes

`PATCH /v1/projects/{id}/tasks/{task}` changes a task's `title`, `description`, `status`
(`open` or `closed`) and `priority` (an integer 0 to 4), and nothing else. Its body may also
carry `version` (the in-process backend of the tests and the local preview checks it; the
endpoint backend does not read it) and `actor` (below). `priority` is taken for real: the
endpoint is asked for `--priority N`, a value that is not an integer 0 to 4 answers 422
"Task priority must be an integer 0-4", and a change that carries none keeps the priority the
task had. Anything else is refused, not dropped:

- a field the route does not take (`assignee`, `labels`, any other name) answers **422
  `invalid_payload`**, "A task change does not take: assignee. A task change takes: title,
  description, status, priority", with the names again in `error.detail` (`unsupported`,
  `takes`). So does a body that takes one field and not another: the whole change is refused,
  not half of it carried out;
- a body that would change nothing (no field, only nulls, only `version`) answers
  422 "Nothing to change";
- a `status` other than `open` and `closed`, a `title` that is empty or not text
  and a `description` that is not text answer 422 with one sentence each. A claim
  is what sets a task in progress (`POST .../tasks/{task}/claim`).

Such a refusal comes before the idempotency key is looked at: nothing is reserved,
nothing is sent to the endpoint, nothing is audited as uncertain, and **the same
key serves the corrected request**. An assignee other than the caller and a label
still have no web route today; a priority now does.

**A child task by a coordinator (kittrial-5bb.434).** `POST /v1/projects/{id}/tasks/{task}/children` files
a child task or a decision under `{task}` through the host's own `coordinate create-child`
([CLI contract](CLI_CONTRACT.md#create-child-version-difference)).
- It needs `coordinate`: a signed-in coordinator or owner, or an agent holding the project's coordinator
  grant. A contributor, a viewer or a worker credential gets 403.
- One 404, "Task not found", answers a parent that is absent, in another project or a record anchor
  (the merge slot included), and a project the caller may not read; nothing is written.
- The body takes `title`, `description`, `type` (task, bug, feature, chore or decision; no epic), and
  optionally `assignee` and `priority` (0-4). Any other field is 422. The Idempotency-Key is required.
  An exact retry returns the same child.
- A successful 201 reply returns `{"id": CHILD_ID, "reconciled": BOOL, "task": {"id": CHILD_ID, "parent": PARENT_ID}}`,
  carrying the nested `task` identity alongside the existing flat `id` (without echoing unverified request fields).
- A decision without its required headings is refused (422) with create-child's sentence naming them.
- The in-process backend answers 501. The task page shows an "Add a child task" form when the project
  read says `can_coordinate`.

**The installation switches, for a coordinator (kittrial-5bb.434).** `GET /v1/projects/{id}/switches`
(`coordinate`) answers `{"schema_version": 1, "items": [{name, state, unlocks, command}]}`.
- The items are `review_workflow_writes`, `checkpoint_provenance_writes` and
  `web_lifecycle_mark_writes`.
- `state` is `on`, `off` or `unreadable`, as each switch's own writers read it. A malformed
  `web_lifecycle_mark_writes` is `unreadable`; the other two read a malformed value as off.
- `command` is the operator's `admin.py ... on --actor OPERATOR`.
- It changes nothing and returns no path, configured value or actor. A contributor or viewer gets 403;
  a non-member gets 404. The project's Settings page shows it to a coordinator.

**Task create takes a priority too.** `POST /v1/projects/{id}/tasks` takes `title`,
`description`, `priority` (an integer 0 to 4; bd's default 2 applies when it is absent) and the
optional `attachments` and `actor`, which is what the new-task form sends
(`web/js/views/task.js`). A field outside that set answers 422 "A task creation does not take:
X. A task creation takes: title, description, priority, attachments, actor". A `priority: null`
is read as absent on both backends, so it makes the default 2 rather than a refusal.

**Eight more write routes refuse a field they do not take, the same way.** Task create, claim,
checkpoint, member change, worker credential issue, agent create, agent change and account
create answer a body that carries a field the route does not take with **422 `invalid_payload`**,
naming the field and the fields the route does take, with the names again in `error.detail`
(`unsupported`, `takes`); nothing is written and the idempotency key is not reserved. A field
the route TAKES whose value is null is treated as absent; a field it does not take is refused
whatever its value, null included. Every body the released web and Python clients
send (`web/js/api.js`, `http_client.py`) is inside the route's set. Every one of these routes
judges the caller's right first, so a caller with no right keeps its 401, 403 or 404 instead of
being shown the route's field list.

Before this (kittrial-5bb.181) a change that carried none of the three fields was
sent to bd as an update with nothing in it. bd answers that with the words "No
updates specified"; the service could not read them and answered **503 "The
operation may have committed; reconcile with the same idempotency key"** for a
change that had not been made, kept the key, and answered the same to every retry,
with an audit entry of outcome `unknown` each time. A field beside one the route
takes was dropped without a word. A key that was left reserved that way on an
installation is not held for ever: the same request under it is now answered 422
like any other, and the key itself lapses a day after it was first used, as every
key does. Until then a DIFFERENT body under that key answers 409 "Idempotency key
reused with a different request payload": send the corrected request with a new
key. An operator has nothing to clean up; the `unknown` audit entries of that time
record requests that changed nothing.

**A task's title**, on create and on a change, is text, not blank, and at most 500
characters (bd's own limit). Anything else answers 422 before the key is looked at:
"Task title must be text and not empty", "Task title must be 500 characters or less
(it has 600)". A description that is not text is refused the same way.

**When bd itself refuses** (kittrial-5bb.185). bd says no in several forms: a JSON
object `{"error": ...}` with exit 1, a line `Error: ...` on standard error, and for a
row it cannot find `Error resolving ID: no issue found matching ...`. The endpoint
handed bd's exit code on as it came, everything that was not 0 was kept as an
operation whose outcome is unknown, and the caller was told **503 "The operation may
have committed; reconcile with the same idempotency key"** for an empty title, a
title of 600 characters or a task that does not exist, with the key kept and an
audit entry of outcome `unknown` each time. Now:

- a refusal bd makes before it writes is a refusal: the endpoint answers return code
  2 with bd's sentence and releases the operation identity; the service answers **404
  "Task not found"** when bd found no row of that name and **422** with bd's sentence
  otherwise. Nothing is kept, the key serves the corrected request, and no `unknown`
  entry is written;
- a refusal is recognised by its form AND its sentence together (`bd_refusals.py`):
  "no issue found matching", "validation failed for issue", "... cannot be empty",
  "invalid priority" and "invalid status", a title that "looks like a flag". A failure that merely has the form of a refusal (a JSON
  error with another sentence, the database's own sentence) is **still an outcome
  nobody knows**, as before: that is the side to err on. A bd that changes its
  sentences falls back to that, and `tests/test_bd_refusals.py` notices it when it
  runs against a real bd;
- **a read is never said to "may have committed"**. A task that does not exist is 404
  on every task route (read, change, claim, checkpoint, review); any other read of
  the tracker that fails answers **503 `unavailable`**, "The tracker could not be
  read just now. Nothing was changed; try again shortly.", and a key sent with it
  is free.

A key that was left reserved by such an answer before this: the same request is now
answered 422 or 404 before the key is looked at; the key lapses a day after it was
first used; until then a different body under it answers 409, and the corrected
request goes with a new key.

**The actor of a task write is the caller's own.** Task create and task change take
an optional `actor`, the attribution label, under the rule of a claim, a checkpoint
and a review: a signed-in member may name only their own account; a worker
credential a label inside its own namespace (`NAME` or `NAME/...`); an agent its
own id. Any other name answers 403 and nothing is written. Before kittrial-5bb.181
these two routes handed the name on as it came, so a member could have a task made
(`created_by`) or changed under any name that does not have the shape of a web
account, a host session's included; a name with that shape was already refused by
the endpoint. Such a row cannot be told from a host actor's own by the row alone.
Two records can tell: the project's audit log has a `tasks.create` or
`tasks.update` entry with the real account at that second, and, when the request
carried an idempotency key, the project's operation journal has its row with both
names (`principal` `user:usr_...` and an `actor` that is not that account).

### Nobody approves work of their own party

An installation setting, **off by default** (kittrial-5bb.199; slice 1a of
[WEB_COORDINATOR_DESIGN.md](WEB_COORDINATOR_DESIGN.md)): `--approval-by-another-party` on
`http_service.py` (the flag is taken whole: an abbreviation of it is refused), or
`"approval_by_another_party": true` in the office service configuration. With it off,
every review rule is what it was: an owner or a superuser approves any contribution, their
own included, and a recommendation is judged by person (an account and its agents).

**What changes on the day it is turned on.** One **party** is an account, every agent
that account made, and every worker credential that account issued. From the next start:

- An owner no longer approves their own contribution, their own agents' work, or work
  delivered under a worker credential they issued, **to anybody**: the credential is of
  their party whoever holds its secret.
- A project with one owner who gave out its worker credentials can approve none of that
  work. It needs somebody of another party who may approve: a second owner, or a
  superuser who is not that owner. Where the only owner is also the only superuser (a
  one-person installation), that second person does not exist until a second account is
  made and named owner of the project (Accounts, then the project's Members panel). Do
  that before turning the setting on.
- A superuser is bound like anybody else for their own party's work, and approves
  anybody else's as before.

**The rule.**

- `approve` is refused with `403`, and nothing is written, when the approver's party is
  the party of the contribution's author or of the task's assignee. The sentence says
  which is true:
  - the author is of the approver's party: "This contribution was delivered by your own
    party: you, one of your agents, or a name that a worker credential you issued holds
    or has held.";
  - the author's name has been held by worker credentials of more than one account, one
    of them the approver's: "This contribution was delivered under NAME, a name that
    worker credentials of more than one account have held. One of those accounts is
    yours, and nothing on the record says which credential wrote it, so it counts as the
    work of each of them.";
  - only the assignee is of the approver's party: "This task is assigned to your own
    party (...). Another account delivered the contribution, but nobody approves work on
    a task their own party holds."

  Each ends: "Somebody of another party who may approve here must approve it: another
  owner of this project, or a superuser. If there is nobody else, a superuser makes a
  second account an owner of this project (Members) and that person approves; where the
  only owner is also the only superuser, that second account has to be made first." On
  the task page the sentence stays in the review form until the page is left.
- `recommend`, the review queue, My work and the brief count by the same parties, so the
  agent of the account that issued a worker credential can no longer recommend work
  delivered under it (with the setting off that work is nobody's, and it can). My work's
  `to_review` holds only work the caller may actually approve: a contribution of the
  caller's own party is left out of that list in every review state (`awaiting-review`,
  `legacy-review-ready`, `awaiting-integration` and `approved`), since approving it would
  be refused. The response's `to_review_note` and the page disclose that omission (the
  field is null with the setting off). The project's review queue still lists every row
  for everybody, with no per-caller mark, so the owner can open an own-party row there
  and request changes on it. The refusal of a recommendation ends by refusing "anything
  else of the same party as the author or the assignee": that covers a credential of the
  agent owner's account, another credential of the account whose credential delivered the
  work, and every account, agent or credential of the assignee's party, as well as the two
  worker-credential directions named earlier in the sentence.

**Whose party a name is.**

- An account is itself; an agent is its owner.
- A name whose first segment is an account or an agent (`ACCOUNT-ID/x`, `AGENT-ID/x`) is
  that account's, before any credential is looked at. Only that account's own credentials
  can write such a name: a worker credential issued with **no** name writes under its
  issuer's account id and any label below it, and an agent's credential under the agent's.
- Any other name written under a worker credential of the project: **every account that
  has ever issued a credential whose name holds it** (the name, or `name/...`), working,
  revoked or expired. No moment decides between them: the record does not say which
  credential wrote it, and the tracker's time stamp can be a second later than this
  service's clock, so "the credential alive at that moment" picked the wrong account
  now and then. Counting each of them only ever refuses more.
- **What "ever held" costs.** Because every issuer of a name is of the work's party, a name
  an account issued and revoked **unused** still belongs to that account for ever: another
  account may take the name (no working credential holds it and the tracker holds no row),
  but work under it is then refused to both and only a third party may approve it. Widen that
  and a project can be left with nobody who may approve: three owners and a superuser who
  each once held a name (issued and revoked unused in turn) leave a fourth party's work under
  it refused to all of them, and only a new account made an owner by a superuser can approve
  it. **No route deletes a worker credential record**, and a revoked record counts for ever,
  so no superuser can clear it. Two owners who each once issued a common name (`ci`,
  `lane-1`), never at the same time, both lose the approval of all work under it. The ways
  out are a third approver or a new name (the writer stamp described below is not built). Refusing a
  second issuer for any name an account ever held, unused included, unless a superuser waives
  it, was considered and is **not** done here: the tracker already refuses (422) a name one of
  its rows holds, refusing the unused case would stop a project reusing a label whose holder
  is gone, and it needs a new superuser waiver route. This is the cost of the rule as decided.
- So that two accounts do not come to share a name without anybody meaning it, **a name
  has one issuer at a time** (whether or not this setting is on; the rule is stated in full
  under "The name a worker credential writes under"): issuing a worker credential whose name
  is held by a working credential that another account issued in the same project (the same
  name, or one holding the other, in any letter case) is `409`, "The name NAME is held by a
  working credential of this project that another account issued (...). A name has one issuer
  at a time: have that credential revoked first, or choose another name", whether or not
  anything was written under it yet. The same account may issue a name it already holds: that
  is how it replaces a credential without a gap.
- **A writer that is no account, no agent and under no credential record is its own
  party.** That is a name written over the host route (a lane with an SSH key): another
  party than every web account, so whoever may approve here approves its work. This is
  the rule, not an oversight; an installation that wants a host lane counted with a
  person gives that person a worker credential or an agent instead.

What would make this exact instead of careful: a **writer stamp on the record**, the id
of the credential that wrote it, kept by the endpoint with the comment. It needs a field
in the canonical contribution and claim records (a new record version, read by older
kits as unknown), the web service handing the credential id to the endpoint with every
write, and the endpoint refusing a stamp from a caller that is not the web service. Then
a name would be traced to the one credential that wrote it and the "every issuer" rule
could go. It is not in this slice.

**It is a rule of the web route only.** An approval made on the host route (`endpoint.py`
over SSH, or run on the server) is not bound by it, on or off: a party is made of web
accounts, their agents and their worker credentials, and the host route knows none of
them (a caller there names its own actor). For the same reason the setting is the web
service's and not a host switch, and the endpoint's `setup-status` cannot report it.

**Where it is said.** `GET /v1/projects/{id}/setup` carries
`rules.approval_by_another_party`, and the set-up page says in one line whether the rule
is on. The service writes one line to its log at every start, "approval by another party
(--approval-by-another-party): on" or "off", and when that differs from the last start
it says so and writes an audit entry `settings.approval_by_another_party` ("off -> on at
service start"); the state file keeps what the last start had. A record that is anything
but a JSON `true` or `false` -- missing, null, a string (`"yes"` and `"false"` included), a
list, an object or a number -- is **unknown**, not off: the start line says the last start
was not recorded, and the audit entry says "unknown -> on" or "unknown -> off". So a lost
ON no longer leaves a later OFF start silent, and a damaged record no longer invents an
"off -> on" change.

**Going back to an older kit.** Remove `"approval_by_another_party"` from the office
service configuration first: an office service older than this setting refuses to start
with a key it does not know. The older web service ignores the state's record of the
setting, and every rule is what it was.

### Coordinators: a role, and a grant that lets an agent approve

Slice 1b of [WEB_COORDINATOR_DESIGN.md](WEB_COORDINATOR_DESIGN.md) (kittrial-5bb.209). Two
things, and an installation that uses neither behaves as before.

**The role `coordinator`** sits between `contributor` and `owner`:

| | viewer | contributor | coordinator | owner |
|---|---|---|---|---|
| Read | yes | yes | yes | yes |
| Claim, deliver, checkpoint, review, recommend, propose | no | yes | yes | yes |
| Approve a contribution, triage a proposal (`reviews.approve`) | no | no | yes | yes |
| Record the owner's decision on a proposal (`decide`) | no | no | no | yes |
| `coordinate` (web merge-slot acquire/release and lifecycle scope/six facts) | no | no | yes | yes |
| Members, worker credentials, archive, the audit, this grant (`project.admin`) | no | no | no | yes |

An owner gives and takes the role on the Members panel (`PUT
/v1/projects/{id}/members/{user}` with `"role": "coordinator"`); making an owner stays a
superuser's. A coordinator who is signed in approves as an owner does, and the setting of
the section above binds them alike.

**The coordinator grant** lets one personal agent approve in one project. Until now no
credential approved anything; this is the one place where that is lifted.

- `PUT /v1/projects/{id}/agents/{agent}/coordinator` (empty body) gives it, `DELETE` on
  the same path takes it away. An owner of that project or a superuser, signed in; never
  a credential, a granted agent included (`403`). Both answer the project's view of the
  agent, and both write an audit record (`agents.coordinator.grant`,
  `agents.coordinator.revoke`) that names the project, the agent and who did it.
- The agent must be a personal agent that works in the project (anything else answers
  `404 Agent not found`, as the other routes of this list do; a worker credential is not
  an agent and cannot be named), enabled (`409`), and **its own account must be a
  coordinator or an owner of the project, or a superuser**: otherwise `409` "This agent's
  account is not a coordinator or an owner of this project, so the grant would have no
  effect. Make the account a coordinator first (Members), then grant the agent." Nothing
  is written.
- The grant is kept with the project, not on a credential: a new or renewed credential of
  the agent has it, and the agent's scopes (one list for all its projects, set by its own
  account) do not carry it. In another project of the same agent it gives nothing.
- What it adds to the agent's credentials there is `reviews.approve` and `coordinate`,
  each only while the agent's account holds it. Nothing else a credential is denied
  opens: members, worker credentials, the audit, archiving, creating a project and the
  grant itself stay refused, and so does the triage of requirement proposals (no
  credential records a disposition; the proposal reads keep answering `can_triage:
  false` to a granted agent).
- **A granted agent never approves its own work or its account's own work, whatever the
  setting of the section above says, and under `by-person` it never approves work under a
  worker credential of its account either.**
- **By default it MAY approve the work of ANOTHER personal agent of the same account**
  (kittrial-5bb.438, at James's direction: "the coordinator is different from the worker").
  - That is the project's setting `agent_approval: by-agent`.
  - An owner may switch a project to the strict `by-person`. There, the party is the full one
    of the section above: its account, that account's other agents, and every name a worker
    credential of that account holds or has held.
- **What a refusal says:**
  - `403`, by default: "This contribution was delivered by this agent itself." (or "This task
    is assigned to this agent itself.", or the own-party sentences below for its account or a
    worker credential), followed by: "On this project a coordinator agent may approve the work
    of another agent of the same person, or of a worker credential of that person issued with a
    name no other account has held (agent approvals: by agent), but never its own work (its own
    sub-workers count as its own work) or its person's own work: somebody of another party who
    may approve here must approve it (another coordinator or owner of this project, or a
    superuser)."
  - `403`, under `by-person`, the sentences of that section said of the agent: "This
    contribution was delivered by this agent's own party: its account, one of that account's
    agents, or a name that a worker credential of that account holds or has held. An agent
    never approves work of its own party, whatever this server's setting for people says:
    somebody of another party who may approve here must approve it (another coordinator or
    owner of this project, or a superuser)."
- **Work under a worker credential of the same person (kittrial-5bb.519).** Under `by-agent`
  the agent also approves work whose name the record proves is a worker credential's of its
  own account, and it is told which case a refusal is.
  - Approved: a name of a worker credential that only this account has ever held in the project
    (working, revoked or expired; a name this account revokes and issues again stays one
    issuer), and `ACCOUNT/label` below the account's own id (only that account's credential
    issued with no name can write it: a session writes exactly its account id, an agent only its
    own id, and another account's credential is bound to its own namespace). The task's assignee
    is judged the same way.
  - Refused, each with its own sentence: a name another account has also held ("Issue a credential
    with a name no other account has held, or set the worker up from My agents."), the bare
    account id, which the account's own session also writes ("Issue the worker's credential with
    a name, or set the worker up from My agents."), and the agent itself, as when another worker
    uses a copy of its credential ("set it up as a new agent from My agents.").
  - The approval record then carries the basis as its `approval_basis` field (below). Only on an
    endpoint that does not advertise that field does it end with the sentence instead ("Approved by
    a coordinator agent of the same person as a worker credential on this task (project setting
    agent_approval: by-agent)."). The web route refuses a caller who writes any of the server's basis
    texts (`422`, below), and the audit event of the write carries `basis`: `worker-credential` or
    `agent`. `by-person` and a damaged setting are unchanged.
  - **Which basis (kittrial-5bb.540):** the delivering author decides it whenever the author is of
    the approver's party; the assignee decides it only when the author is independent
    (`http_authority.by_agent_approval`, the author first, so the first basis found stands). The
    sentence and the label therefore name the KIND of party, with the indefinite article ("an agent
    on this task", "a worker credential on this task", r2), which is true whichever of the two
    decided and whoever else is on the task. The hint of `GET /v1/agents/me/next` is read from the
    same decision and names the party that decided: "A contribution by another agent of your person
    …" or "… under a worker credential of your person …" when the author decided, and "A
    contribution on a task assigned to another agent of your person …" or "… assigned to a worker
    credential of your person …" when the author is independent and the assignee decided.
- **People are not affected:** a person's approval follows the installation's setting as
  before.
- **The setting:** `PUT /v1/projects/{id}/agent-approval` with
  `{"agent_approval": "by-agent" | "by-person"}`.
  - Who may change it: an owner of the project or a superuser, by session. Anybody else gets
    `403`, and a credential never may, so no agent sets the rule that judges it.
  - What is recorded: who set it and when, audited as `projects.agent_approval`.
  - Where it shows: `GET /v1/projects/{id}` answers `agent_approval` (`mode`, `set_by`,
    `set_by_display_name`, `set_at`) and `can_set_agent_approval`, and the project's Settings page has
    an "Approvals by coordinator agents" panel.
  - Damage: a damaged stored value reads as the strict `by-person` (with `damaged: true`), never
    as the default.
  - Storage: it lives in this service's state, and the web route and the web integration
    (below) apply it. The host route compares actor names, so over ssh an agent of the same
    person was never refused, and a project set to `by-person` here is not strict over ssh.
- **Integration follows the setting and the grant (kittrial-5bb.560).** The approval row of
  `GET .../integration-check`, the standing approval and the `reviewed`/`integrated`
  affordances of `GET .../lifecycle`, and the `reviewed` and `integrated` writers ask the
  approve route's decision again, from the present state, whenever the approver is of the
  author's or the assignee's party.
  - It is re-decided on every read and write, not taken from the record. An approval already
    recorded stops integrating when the project is switched to `by-person` or its setting is
    damaged, or when the agent's grant ends: the grant is deleted, the account loses its
    role, or no credential of the agent is still live (revoked, expired on the decision clock
    or on its own raw deadline, past the 366-day cap, or issued to another account than the
    agent's). The row then reads `allowed: false` and the writers answer `409`, both with "The
    approval must be from another party than the author and current assignee".
  - The same holds the other way: switching back to `by-agent`, or giving the grant again,
    lets an older approval integrate again. A worker-credential name that another account
    is issued later becomes shared, and an approval recorded under it then refuses.
  - The host (ssh) route is not changed: it still compares actor names.
- **What an agent sees, and agents set up before this release (kittrial-5bb.518).**
  - The brief (`GET .../tasks/{task}/brief`) answers `review.approval_permission` for a delivery awaiting
    review: `may_approve`, a `case` (`another-agent`, `worker-credential`, `own-work`, `own-person`,
    `own-worker-credential`, `independent`), a sentence (a refusal's is the approve route's own 403 text, word for word), and the setting (`mode`, `set_by`, `set_by_display_name`, `set_at`,
    `damaged`). The queue rows, My work and `GET /v1/agents/me/next` carry the same. It is informational
    and is worked out by the functions the approve route calls, so it never disagrees with the route and
    grants nothing. `waiting_for_approval` says someone else must approve only when a coordinator agent
    may not.
  - `.orchestra/AGENT.md` is written once, at set-up, and the server never changes it. A file written
    before this release has no first line "AGENT.md version 2 (kittrial-5bb.518)" and a rule 9 that does not
    mention the setting. `GET /v1/agents/me` answers `agent_md` (`version`, `note`) so an agent can tell its
    copy is old; the server's reads are authoritative over the file. To refresh it, the agent's owner
    re-runs set-up from My agents, which writes the current file. Nothing is lost by not doing so: who may
    approve is unchanged by this release.
- **An approval only this setting let through says so.**
  - The web service records the approval's `approval_basis` (`same-person-agent`, or
    `same-person-worker-credential` for a worker credential of its person) as a field of
    the `approve` record, and the approver's summary stays their own words (kittrial-5bb.515,
    release B). It does so only when the endpoint's machine-readable `review` help lists
    `approval_basis` under `optional_fields.approve`; for an endpoint that does not (a kit before
    the readers' release), it appends to the summary instead: "Approved by a coordinator agent of
    the same person as an agent on this task (project setting agent_approval: by-agent)." (or "…
    as a worker credential on this task …"). Before kittrial-5bb.540 the sentences said "the agent
    that delivered it" and "the worker credential that delivered it", and in its r1 "the agent on
    this task" and "the worker credential on this task"; records already written keep their words.
    The route answers `422` to a request body that names `approval_basis`. Release order and the
    rollback boundary are in [OPERATIONS.md](OPERATIONS.md#the-approval-basis-field-release-order-and-rollback-kittrial-5bb515).
  - The audit event of the review write carries `same_person_coordinator: true`, the author,
    the assignee, the mode, and who set it (or `default`) and when.
  - In the sentence form, if the caller's summary leaves no room for that sentence within the
    1200-character bound, the route answers `422` and says how many characters to cut. Nothing is
    written. The field form appends nothing, so the whole 1200 characters are the approver's.
  - **The text gate (kittrial-5bb.540).** The web route refuses a caller-written basis text with
    `422`, naming the text it found and saying that only the server writes the basis, and writes
    nothing. It checks the `approve` and `recommend` summaries and the `contribute` summary, which
    the task page draws directly above the server's line. It refuses:
    - either sentence and either field label, as they are now or were before (with or without
      "Allowed by:"), and either sentence without its "(project setting ...)" tail, compared after
      NFKD, casefold, and dropping format characters, marks, whitespace, punctuation, symbols and
      brackets;
    - the label "Approval basis" followed by a colon (`:`, or a colon that survives NFKD such as
      `∶` `ː` `꞉` `։` `˸`), anywhere and in any markup (`**Approval** **basis**:`, any number of
      spaces, none, or a newline between the words, quotes or `>` `}` `)` `]` before the colon,
      `Approval.basis:`, `approval_basis:`, mid-line), compared after NFKD, casefold and dropping
      format characters and marks; and the label followed by a dash (`-`, `‐` to `―`, `−`) when a
      basis token or "coordinator agent" follows it;
    - "Allowed by" and any of those colons or dashes when a basis follows it, however far on: a
      basis token, "coordinator agent" (with or without "a" or "the"), "project setting",
      `agent_approval` or `by-agent`.

    The two words are one label only when what lies between them is not a sentence end (`.`, `!`
    or `?` followed by whitespace) or a blank line, so "Needs approval. Basis: all tests pass." and
    "Ready for approval", a blank line, then "Basis: CI is green" are prose. After a dash the
    setting's words are prose too ("the approval basis — by-agent mode works as documented").

    A quoted mention followed by prose ("'Approval basis:' was wrong on the previous review.") is
    allowed unless a basis token or "coordinator agent" follows it anywhere, and so are words that only resemble the texts ("approved", "basis", "Allowed by: the CI
    run"). Lookalike letters of another script (Cyrillic, dotless i) remain. So do the costs of reading a
    sentence end or a blank line as prose: "Approval. basis:", "Approval! basis:", "Approval? basis:" and
    "Approval… basis:" pass, and so does the dash with the setting's words ("Approval basis — by-agent"); a
    sentence end inside markup or quotes ("Needs **approval.** Basis: …"), a semicolon and the ideographic full
    stop (U+3002) do not end the label, so those honest texts are refused. A line break is what Python's
    `str.splitlines` reads: `\r\n` is one break, and `\r\n\r\n` and `\r\r\n` are a blank line. The gate reads
    breaks after it drops format characters and combining marks, which is stricter than what a reader sees
    (`\r`, U+0301, `\n` prints as two lines, and the gate reads one break); the brief's continuation indent covers
    the display side. NFKD can lengthen a summary up to 18 times (U+FDFA), so the gate caps the normalised
    text, not the raw one: a summary longer than four times the summary limit once normalised (4800 characters)
    is refused 422, "too long once normalised", on approve, recommend and contribute. Under that cap the gate
    reads the whole text after a label. An overlong contribution summary is still refused by its own limit,
    in the canonical write's words, before either check. HTML entities
    (`&#65;pproval basis:`) pass, but every surface draws summaries as plain text, so they show
    literally. In the host's text brief, a caller's multi-line field (the title, the owner, intent,
    acceptance, current position, next step, an assignment reason, and each field of `brief
    --full`) has its continuation lines indented; behind that, any other line of the brief that
    starts with the label is indented too, so only the server's line starts with "Approval basis:".
    A line ends at every line break (`\r`, `\x0b`, `\x0c`, `\x1c`-`\x1e`, U+0085, U+2028 and U+2029
    as well as `\n`), so the rule also holds for text that reaches the brief through an attention
    item or the review record, where U+2028 and U+0085 are kept as they are.
    The field is the protection; the gate is defence in depth for the texts drawn beside the
    server's line. The host route does not apply it, so the
    audit entry stays the authority.
  - **A retry after the basis moved (kittrial-5bb.540).** If the task is reassigned between an
    approve and its retry, so that the basis would now be different, the first record and its basis
    stand on every path and nothing is written again, but the answer depends on the path:
    - the same `Idempotency-Key`, and the service kept the first answer: `201`, the same body;
    - the same key after an uncertain `503` (the service kept no answer, so the route runs again
      with the new basis): `422` "Canonical command rejected the request", detail "Operation
      identity reused with a different request";
    - the same `operation_id` under a new key: `422`, detail "ValueError: Operation ID already used
      with different payload or actor";
    - reassigned to the approver's own work: with the same key and a kept answer, `201`, the same
      body, as on the first path; after an uncertain `503`, or under a new key, `403`, the approve
      route's own refusal.

    After either `422` or the `403`, re-read the brief: the approval is recorded, with its first
    basis. With the basis unchanged, the same key after a `503` answers `201`, and the same
    `operation_id` under a new key answers `201` with `reconciled: true`.
- It is read from the present state on every request, by the web service and again when
  the endpoint authorizes the write. Each of these ends it at the agent's next request:
  the grant is removed; the account is made a contributor or a viewer; the account is
  removed from the project (`DELETE /v1/projects/{id}/members/{user}`), or the agent is
  taken out of the project **by any route** (the project owner's
  `DELETE /v1/projects/{id}/agents/{agent}`, or `PATCH /v1/agents/{id}` by its account or a
  superuser): in both of these the grant is deleted and audited as a revoke with the
  reason ("the account was removed from the project" for the first), so it does not wait
  in the state for the account or the project to be put back, and an account that is added
  again as a coordinator has agents that approve only after an owner grants them again;
  the agent or its account is disabled. A grant whose account was lowered (to contributor
  or viewer) stays on record and shows as "Granted, no effect" until the account is raised
  again or the grant is removed.

**An agent's history (kittrial-5bb.365).** It is read from the service's audit, and nothing is
rewritten. It covers credentials issued, revoked and extended, the agent disabled,
enabled or changed, its owner's account disabled, and projects and coordinator grants
given and taken; each with who and when, newest first, at most 50 (`omitted` counts the
rest). There are two views:

- `GET /v1/agents/{id}/history` is the agent's own view, for its account or a superuser.
  It names each credential by its label, read from the credential record while that record is kept (the audit itself never holds a label), and shows the scopes before and after a change.
  Anyone else gets the same `404` an unknown id gets, and a credential cannot read it.
- `GET /v1/projects/{id}/agents/{agent}/history` is the project's view, for its owners and
  admins. It shows no label, no scopes and nothing about another project, and nothing from
  before the agent was given THIS project.
  - The time of the grant is the agent's `agents.project.granted` audit event. The service
    writes one for each project granted since this change.
  - A grant older than that has no recorded time, so this view then lists nothing and says
    why. It never shows the agent's history from another project.
  - An agent not granted the project is the same `404` as the project's agent read.

`GET /v1/projects/{id}/audit` also lists the events of agents whose grant names the project
at the time of reading, tagged `agent: {id, name}` and cut to the same project view. A
disable is one row with `revoked_count`. An agent taken out of the project drops out of the
list: it is a view of the current grants, not a log of the project. `notes` says when the
service no longer keeps an agent's oldest events (see docs/OPERATIONS.md, "How long the
audit keeps events").

`GET /v1/projects/{id}/agents` and `.../agents/{agent}` carry `coordinator` for each
agent: `null`, or `{granted_by, granted_by_display_name, granted_at, effective,
no_effect_because}`; the last is `null` while the grant has effect, else `agent-disabled`,
`account-disabled`, `account-role` or `issuer-role` (the person who gave it is no longer an
owner here), and the page says which. `release` carries the same field and words. A record
of grants in the state file that is not an object answers `503` to a new grant, with a
sentence and no write.

**A grant is rooted in the person who gave it (kittrial-5bb.410).** A coordinator grant or a
release grant counts only while its issuer (`granted_by`) is an enabled account that is a
superuser or an owner of the project. It is read live on every decision by the web service
and again by the endpoint, on every coordinator route and for the requirement editor.
Demoting, removing or disabling the issuer ends the grant at the next request; making the
issuer an owner again restores the same record, because nothing is rewritten; an owner who
gives the grant again replaces a record whose issuer no longer qualifies, but over a record
whose issuer still qualifies it changes nothing: the old issuer stays on record. A record with
no readable issuer is no grant.

On upgrade, grants given by someone who is no longer an owner stop having effect. Before
deploying, list them. The check is read-only (the state file is read as JSON and no store
is opened, so it is safe beside a running service):
`python3 http_service.py --state <STATE> --list-dormant-grants`
Each item names the kind (`coordinator` or `release`), the project, the agent, the issuer
and why (`issuer-missing`, `issuer-disabled` or `issuer-not-owner`). For each one an owner
either gives the grant again or leaves it ended. An empty list means nothing changes.

A superuser's agent and the requirement editor differ on purpose. `decide()` reads a
superuser as an owner of every project, so a superuser's agent holding a grant reads every
lane, and coordinates, in a project the superuser is not a member of. The requirement
editor needs the project membership (kittrial-5bb.318 item 3) and refuses that agent
exactly as it refuses the superuser's own session. `tests/test_grant_issuer.py` pins both
answers; neither rule was widened.

The
project's Agents page (`#/p/NAME/agents`; on the settings page before kittrial-5bb.522 slice 2) lists "Agents in this project" for an owner with a "Make
coordinator" or "Remove grant" button on each row, and shows the server's sentence when a
grant is refused. `GET /v1/agents/me/next` tells a granted agent of a contribution by
another account "You hold the coordinator grant in this project: review it, then approve
it or request changes". It never lists its own party's work for approval, except the work of
another agent of its account under the project's default `agent_approval: by-agent`
(kittrial-5bb.438), which it lists as "A contribution by another agent of your person awaits
review.", and the work of a worker credential of its person that the approve route lets through
(kittrial-5bb.519), listed as "A contribution under a worker credential of your person awaits
review.". When the author is independent and the task is assigned to such an agent or worker
credential, the assignee decides, and the hint says "A contribution on a task assigned to another
agent of your person awaits review." or "… assigned to a worker credential of your person …"
(kittrial-5bb.540 r2). It decides each with the same functions as the approve route, so it never
lists work the route would refuse: not the agent's own work or a sub-label of it, not the bare
account id, and not a name another account has held. It lists no closed task, although the
approve route and the endpoint approve one with the same decision, the same record and the same
label (pre-existing; the hint is the only place that is silent).

Like the setting above, this is the web route's: an approval on the host route
(`endpoint.py` over SSH, or run on the server) knows no accounts and no grants.

**The host's coordinator rules and the web route.** The host has three rules of its own
(`lifecycle_authors`, `independent_approval`, `coordinator_writes` in
`deployment.private.json`; OPERATIONS.md, "The coordinator rules"), all off by default.
`coordinator_writes` is about **names on the host route**: with it on, the endpoint refuses
an approval from a name that is not listed there. **On the web route the service's own
authority decides instead**: an owner, a coordinator by role, or an agent with the
project's coordinator grant approves with `coordinator_writes` on and nobody listed, because
the endpoint reads that authority again from the live state for every such request and
does not go by a name the caller sends. An agent WITHOUT the grant is refused there even
when the request claims the approval (tested through the real endpoint). A web
coordinator is not thereby a listed operator of the host: the merge slot and the lifecycle
facts are not on the web route. `independent_approval` applies to the web route as well.

**What the owner of a project should know about a grant** (each as the review ran it, and
accepted as the design):

- A grant on record takes effect again **without a new decision by an owner** when the
  agent's account, after it was lowered, is made a coordinator or owner again, or the
  agent is enabled again. (An account that was removed from the project has no grant
  left: see above.) To end it for good, remove the grant.
- A grant stays when the owner who gave it is lowered or leaves.
- Two granted agents of two accounts may approve each other's work: they are two parties.
- A grant works in an archived project as every other write there does.

**Who coordinates, for every member** (kittrial-5bb.198). `GET
/v1/projects/{id}/coordination` answers anyone who may read the project (a member of any
role, a superuser, an agent's credential, as the members list does) and changes nothing:

- `people`: the members whose role coordinates (`coordinator` and `owner`), each with
  `user_id`, `display_name` and `role`. A disabled account is listed as the members list
  lists it; only a reader who administers the project gets `disabled` on each row.
- `agents`: the agents whose grant has effect now, each with `name`, `owner_display_name`,
  `granted_by_display_name` and `granted_at`. Not the agent's id, actor or credentials. A
  grant on record without effect is left out, and why is said only on the owner's panel.
- `web_rules`: this service's own rule, `approval_by_another_party` (the setting of the
  section above), with `on` and a sentence.
- `host_rules`: `{state, rules}`. With a host behind the service `state` is `available`
  and `rules` lists the host's three coordinator rules with `on` and a sentence, read
  through the read-only `setup-status` endpoint action, of which nothing else is
  returned. Otherwise `rules` is empty and `state` says why: `unknown` (the host could
  not read its settings or could not be asked), `unavailable` (its endpoint predates the
  read) or `not-applicable` (no host).
- `host_operators`: `{state, operators}`: the installation's operator list, read fresh
  through the web-service-only `host-coordination` action (below), with the states of
  `host_rules`.

The project's People and Agents pages show it as "Who coordinates" to every member (on
"Members & settings" before kittrial-5bb.522 slice 2), with no control on it, and read it again
after an owner changes a role (People) or a grant (Agents) there.
A superuser of the server may also act as a coordinator in any project; the page says
so.

**Host session names** (kittrial-5bb.198). Where a project is known (the task list, a
task, its brief and history, a claim refused because another holds the task, the merge
slot), an actor `session-<uuid>` that is no account or agent is shown by the name it was
registered with and the principal it is mapped to, "Cloud lane (person james)"; the id
stays in the answer beside the name. The names come from the `host-coordination` action
and are reused for 30 seconds per project, so a session registered just now may show by
its id that long. With no host, an older host or a registry that cannot be read, the id
is shown as before.

**The two host reads.** `host-coordination` (one project: `operators`, and `sessions` as
`{actor, name, principal}`, or `null` with `sessions_note` when the registry cannot be
read) and `host-projects` (no project: the initialized projects whose creation, if any,
finished) are read-only endpoint actions: no lock, no write, no arguments. The web service
sends them without an authority block; they are not in the endpoint's capability table.
Both are in the endpoint's `SERVICE_ONLY_ACTIONS`, so a key bound to a project or a
principal is refused them before anything is read: a worker's key is not told the
operator list, other sessions' names or the runtime's other projects. Run on the server
without a bound key, they answer as they answer the web service.

**Going back to a kit older than this one.** First, in every project, set every member
whose role is `coordinator` to `contributor` or `owner`, and remove every coordinator grant.
The older kit opens the state file unchanged, but it does not know the role: such a member
and their agents are **locked out of the project, reads included**, and the grants stay in
the file, where they take effect again at the next upgrade. A page cached from the older
kit shows a coordinator as a viewer and offers no Approve; this kit's page against the
older service offers "Make coordinator" and gets `404`.

### The merge slot is not a task

Each project has one merge slot, `PROJECT-merge-slot`, an internal record. On the host it
is stored as an ordinary row, so earlier kits listed it as open, unclaimed work and
offered it to agents.
- It is in no task list, queue, `GET /v1/me/work` or `GET /v1/agents/me/next`, and it
  is not counted as claimable.
- Reading it as a task (the task, its brief, its history) answers 404.
- Claiming it, editing it, or posting a checkpoint or a review on it answers 409 with
  "PROJECT-merge-slot is the project's merge slot, an internal record, not a task".
- **The slot is the row with the exact id `PROJECT-merge-slot`** (or the type
  `merge-slot`), on every path: listings, reads and writes. The label is not part of
  the rule: a slot whose label was removed on the host is still the slot. A project
  name holds no hyphen, so a task whose id only ends in `-merge-slot`
  (`PROJECT-x-merge-slot`), or that only carries the label, is still a task.
- **No contributor write reaches it over SSH either.** Every `bd` write names the rows
  it writes, each name is resolved through bd before the write (bd resolves an id
  from any part of it: `slot`, `merge`, even a lone `-`), and a write that resolves
  to the slot is refused. See CLI_CONTRACT.md, "Raw bd writes: which rows a command
  names".
- **The label `gt:slot` is reserved.** No contributor adds, removes or replaces it on
  any row, so a task cannot be hidden with it and the slot cannot be exposed by taking
  it off.
- **A damaged slot is repaired by `merge-create`** (`coordinate`). It restores the
  label, clears an assignee, and sets the status from the holder bd recorded: in
  progress while held, open when free. It names no new holder and releases nobody. The
  answer lists what was changed in `repaired`. `merge-check`, `merge-acquire` and
  `merge-release` on a slot that is unavailable with no holder now say to run it.
- The web service never offers the row with the id `PROJECT-merge-slot`, whatever the
  endpoint lists (an older endpoint listed it in `work`).

### Personal agents

An agent is a personal identity owned by one user; it pulls work over the same REST
API instead of reading HTML. Create one with `POST /v1/agents` (session authority),
giving `name`, an optional free-text `working_directory` hint for the owner's own
machine, `tool`, `machine`, `notes` and the `projects` to grant. The response carries
the agent record, the setup payload and the credential secret **once**; an exact
idempotent retry returns `200` with `secret_available:false` and never re-delivers it.

The setup payload writes `.orchestra/agent.json` with the server URL, the agent id and
the project ids and no secret, and `.orchestra/` stays out of Git. The secret belongs in
a per-agent curl config file in the user profile (`%USERPROFILE%\.orchestra-agent-<name>.curlrc` on Windows, `~/.orchestra-agent-<name>.curlrc` on macOS/Linux, mode 600) holding one line `header = "Authorization: Bearer <secret>"`; every call hands curl that file with `-K`. An environment variable is only a secondary fallback (`ORCHESTRA_AGENT_SECRET`).
This is the owner's practical update of 2026-09-29, which supersedes the "VS Code secret
storage or the OS credential store first" wording of owner decision 9 on
kittrial-5bb.22: an agent running in VS Code cannot read those stores, while curl reads
the file itself. `<name>` is the agent name as a slug (lowercase letters, digits and
hyphens, at most 40 characters; `agent_slug()`), and the setup payload returns the exact
names as `secret_file`. Because two agents of one owner share a user profile, the
service refuses (`409`, naming the clashing agent and the file) to create or rename an
agent whose file name would equal that of another agent of the same owner: "Build bot",
"build-bot", "Build_Bot" and "Build.bot" are one file, as are names that agree in their
first 40 characters. A name must contain a letter or digit, so the generic
`.orchestra-agent-agent.curlrc` never arises for a new agent. Different owners may use
the same name. Clashes already present in older state are left alone and stay readable;
rename one of them (to a name that does not clash) before setting up its folder. Windows steps come first:

1. Open Notepad and paste the one line with the secret shown once.
2. File > Save As, "Save as type: All files (*.*)", file name
   `%USERPROFILE%\.orchestra-agent-<name>.curlrc` (Windows file dialogs expand
   `%USERPROFILE%`; no `.txt`). On macOS/Linux save `~/.orchestra-agent-<name>.curlrc`
   and `chmod 600` it.
3. Test it: `curl.exe -fsS -K "$env:USERPROFILE\.orchestra-agent-<name>.curlrc"
   <server>/v1/agents/me` in PowerShell, or `curl -fsS -K ~/.orchestra-agent-<name>.curlrc
   <server>/v1/agents/me`. Success prints the agent's JSON; `401` means a wrong secret or
   header line; curl's "cannot read config from ..." (exit code 26) means a wrong file
   name or a `.txt` extension.

The web interface's setup dialog shows these steps with Copy buttons (the line with the
real secret only in the dialog that has just issued it), and `.orchestra/AGENT.md` and
the setup prompt name the agent's exact file and use `curl.exe -K`/`curl -K` for every
call. The setup snippet and the resume prompt never show the secret on a command line: a
literal `export` would persist in shell history and the process list, and curl reads the
header from it with `-K`, so no shell expansion ever puts the secret in the
process list either. A lost secret is replaced, never re-shown: `POST
/v1/agents/{id}/credentials` issues a new one (the old credential works until revoked
with `POST /v1/agents/{id}/credentials/{credential}/revoke`).

That revoke takes one optional body field, `keep` (kittrial-5bb.630 r2, r3). There are two kinds of revoke.
**A manual revoke** sends no `keep`. The Agents table uses one for a **dead** key (expired or otherwise not working),
since revoking it cannot take away a working key. **A guarded revoke** sends `{"keep": "<newer credential id>"}`. The
table uses it for an **older working** key, and names the newest working key of the same scope set, which must stay.
The service checks `keep` under the store lock, before anything changes, and also before the no-op answer for a key
that is already revoked. The kept key must be the same agent's, not the key being revoked, not revoked, working now,
of the same scope set, and newer. Otherwise the answer is `409`. The target is left as it was: a working key stays
live, and a key already revoked stays revoked; no
`agents.credentials.revoked` event is committed; and the refused request is recorded once, as a route audit record
(action `agents.credentials.revoke`, outcome `rejected`, reason `conflict`). So a key that stopped working while the confirmation was open never takes the last working key with it.
A supplied `keep` must be a credential id: `null`, an empty string or any other type is refused (`422`), and so is
a body that names `keep` twice (kittrial-5bb.660). Only an **absent** `keep` is a manual revoke. Any other body field
is refused.

#### The service's own certificate route, and the set-up dialog (kittrial-5bb.203)

A service started with `--cert`/`--key` serves its own public leaf certificate at
`GET /v1/service/certificate` **without a log-in**: the answer is
`{"certificate": "<PEM>", "sha256": "<fingerprint>"}`, where the fingerprint is the SHA-256 of the
certificate's DER as uppercase hex pairs joined by colons — the same string
`openssl x509 -in <the certificate file> -noout -fingerprint -sha256` prints and the VS Code bridge
extension shows before it trusts the server. What is served is the certificate the TLS handshake
presents first, taken from the loaded TLS context: after `load_cert_chain` the service makes one
in-memory handshake against that very context (`ssl.MemoryBIO` and `wrap_bio`, no socket, standard
library) and keeps `getpeercert(binary_form=True)`, the DER of exactly the certificate a real client
receives first, re-encoded here as the kit's own PEM. The `--cert` file is never read a second time
and no armour is pattern-matched, so nothing OpenSSL does not itself load can reach the answer, and
the private key is never served (a key's DER base64 inside `CERTIFICATE` armour, indented or after a
line that merely ends with the armour, is invisible to the loader and to this route alike). A
`TRUSTED CERTIFICATE` or `X509 CERTIFICATE` label, an older certificate kept above the real one and a
comment that merely names the armour lines cannot make the route answer a certificate the handshake
does not present. There is no size cap and no
per-block cap any more — the route decodes nothing — so a 64 MB file does not make every anonymous
GET answer 64 MB: the answer is one leaf, about 1.2 kB. A service without its own certificate —
plain HTTP, or the first-install tunnel — and a context against which the in-memory handshake cannot
be made answer the ordinary `404`: nothing is served there, never a `500` and never the raw file, and
neither case keeps the service from starting.

The My agents set-up dialog reads that route, shows the fingerprint and offers a Save button. It
does **not** write the VS Code workspace settings and does not save a certificate for the
extension: since extension 0.9.0 the extension shows the server certificate's fingerprint on first
contact and asks the person to trust it, and its own "Orchestra Bridge: Set up" command writes the
workspace settings itself from the credential file's `# server = ADDRESS` line. So the set-up
prompt writes:

- the two files in `.orchestra/`, and the `.gitignore` line when the folder is a Git repository;
- into the credential file, as its first lines, `# server = <address>` (the address the page itself
  was loaded from, not the configured public address, which may be a name that does not resolve on
  that network) and, when the service has its own certificate,
  `# server certificate sha256 = <fingerprint>`. The prompt's command *rewrites* the file: it
  removes any earlier copy of those lines and puts each on its own line ending with a newline, so a
  second set-up changes nothing and the dialog's Notepad path — whose file has no final newline —
  cannot glue a comment onto the `header = ...` line. The secret is never printed and never put on a
  command line: the POSIX command runs in a subshell under `umask 077`, so the same-directory
  temporary file that receives the header line is created mode 600 from its first byte (before this
  fix it was created with the umask's mode and held the secret until its `chmod 600`), and then moved
  over the original; the PowerShell command runs in its own scope (`& { ... }`), so the variable that
  held the file's content does not stay in the session. Both forms leave the file ending with a
  newline. If the credential file is a symlink, the move replaces the symlink with a regular file and
  the old target keeps its own content: keep the credential file a regular file. Nothing is printed,
  and `curl -K` reads the result as before.

The dialog's certificate block says what comparing the fingerprint proves and what it does not: the
page and the fingerprint come over the same connection, so a third party who can serve the page
serves his own certificate and his own fingerprint, and the comparison only shows the extension
reached the same endpoint the browser did. The independent source is the operator reading the value
on the server itself: `openssl x509 -in <the certificate file> -noout -fingerprint -sha256`.

Nothing in any of it holds the secret: the prompt sends the agent to the secret only through
`curl -K`. The same prompt is written for an agent that reviews other agents' deliveries, and it
names the window's role (`worker` or `reviewer`) so the person chooses the same in the extension's
own set-up. What the person still does once is said in the dialog: install the extension, run
"Orchestra Bridge: Set up" (and compare the fingerprint it shows), reload the window, click the
first wake.

**Step-by-step setup wizard (`kittrial-5bb.329`, slice 4 of `docs/ONBOARDING_DESIGN.md`; one action
per screen since `kittrial-5bb.348`).** The setup dialog and the standalone `#/setup` route show ONE
screen at a time: a short title, at most two short sentences, the screen's one action (a button, a
choice, or one command with its Copy button) and `Back` / `Next`; any explanation is behind a
collapsed "More about this". Only the current screen is in the dialog, so another screen's command
is absent, not hidden. The first screen chooses the **operating system** (`Windows (PowerShell)`,
`macOS`, `Linux`, auto-detected from `navigator`) and what the agent runs in (`kittrial-5bb.456`:
VS Code with **Orchestra Bridge 0.14 or later**, VS Code with an older Bridge or none yet, or **No Bridge**:
Claude Code, Codex, a command-line agent, which takes the longer path without the *Set up in VS Code*
screen; `screenPlan({vscode: false})`); the second chooses what the agent does (worker first; reviewer
also gets other people's deliveries). The rest of the screens are `screenPlan()` in
`web/js/agentSetup.js`:

- **Orchestra Bridge 0.14 or later** (the short path): *Save your secret* → *Restrict the file*
  (macOS/Linux only) → *Set up in VS Code* → *Start the agent*. The extension's own "Orchestra
  Bridge: Set up" fetches and checks the certificate, tests the connection, writes
  `.orchestra/agent.json` (`config_path`) and `.orchestra/AGENT.md` (`guide_path`), adds
  `.orchestra/` (`gitignore_line`) to `.gitignore` from `GET /v1/agents/me` (which includes the
  secretless `setup` bundle), and compares the open folder with `working_directory` (offering
  `PATCH /v1/agents/me` with `{"working_directory": "..."}` when they differ). So this path has no
  certificate, rewrite, self-check or save-files screen.
- **An older extension, or curl only** (the longer path): *Save the certificate* and *Move the
  certificate* (when the service has its own) → *Save your secret* → *Update the credential options*
  (the rewrite command, when there is a certificate; otherwise *Restrict the file* on macOS/Linux)
  → *Test it* (the self-check) → *Save the agent's files* → *Set up in VS Code* → *Start the
  agent*.

*Save your secret* shows the copyable lines and the file to save. Bridge uses the server
and optional certificate-fingerprint comments with the secret header. A curl setup with a
custom certificate saves the header to the `.curlrc.pending` file shown on the screen. On
macOS/Linux the wizard gives a command to prepare that file with mode `600` first. When opened directly with a fresh
secret on a service with its own certificate and no chosen route for that agent in this tab, the
screen first asks **How does this agent connect?** (the same three routes as the first screen:
**VS Code with Orchestra Bridge 0.14 or later**, **VS Code with an older Bridge, or none yet**, or
**No Bridge: Claude Code, Codex, a command-line agent**) with no preselected default before showing
the credential lines. The curl path leads to **Update the credential options** after saving
and moving the certificate. The local command creates the usable curlrc with the absolute
certificate path and removes the pending file after the save. On macOS/Linux it sets mode `600`.
With the server line in
the file, the Bridge's Set up proposes the server itself. Opened without a secret (the agent's
card), that screen says in one line why (`This page cannot show the secret again. Issuing adds a
NEW credential; the others keep working until revoked.`) with the **Issue a new secret** button
right there, and the new secret's lines appear on the screen at once. The secret is shown on that
screen only, never stored (the secretless `sessionStorage` state `orchestra.agentSetup.v1` holds
the agent, the path, whether a route was explicitly chosen, the screen, the system and the role, so
a reload resumes the screen), and never in the folder files, the prompts or a command line.

**Every error raised while the wizard is open is shown inside it**, on the current screen, in full
(the sentence and the request id). Before `kittrial-5bb.348` a failed issue showed only a toast,
which `document.body` draws UNDER a modal dialog (the browser's top layer): at the office it was a red
box behind the wizard. Site-wide, a toast raised while a modal dialog is open is now drawn inside the
topmost one (`toastLayer()` in `web/js/dom.js`).

**Move the certificate**: browsers strip the leading dot when saving `.orchestra-agent-<slug>.crt`
into `Downloads`; the filled-in `Move-Item` / `mv` command moves it into the user profile with the
dot restored, and with nothing in `Downloads` prints one plain sentence (`Click Save certificate
first, then run this again.`). **Update the credential options** runs the local writer
(`credentialFileCommand`). It expands `%USERPROFILE%` on Windows and `$HOME` on macOS/Linux,
preserving drive letters and escaping the path inside the curl configuration. It writes the
comment lines and `cacert` value with the actual profile path. On a repeat it can update the
options in the saved curlrc. **Test it** uses `checkCommands` to inspect the saved file and make
one local authenticated `GET /v1/agents/me` with normal TLS certificate verification when HTTPS
is used. It passes a 64 KiB size limit and a 20-second timeout to curl.
Curl versions before 8.4 cannot enforce that size limit on a chunked reply.
The timeout still bounds the transfer. The dialog checks the matching agent’s fresh
check-in with its existing signed-in read. See [curl's size limit](https://curl.se/docs/manpage.html#--max-filesize). `CURL_ERROR_LINES` (behind "More
about this") covers `curl` exit codes `2`, `26`, `35`, `60`, `77` and `HTTP 401`. **Save the agent's
files** is the **Save to agent folder…** button with the agent's recorded folder path printed beside
it (it passes the last chosen directory handle as `startIn` to `showDirectoryPicker`); the setup
prompt and the two files to copy by hand are behind "More about this".

**A command-line proxy** (`kittrial-5bb.348`): an office PC's `HTTPS_PROXY` sent curl to a corporate
proxy that cannot reach the internal server; it hung and then answered with its own HTML page (HTTP
503). Every curl the wizard gives carries `--noproxy HOST --max-time 20`, HOST being the server's own
host (never `*`: only this server bypasses the proxy), and the self-check no longer uses `-f`: when
the answer is not the kit's JSON (a web page, a 5xx without the kit's `{"error": {...}}`, no answer
within 20 seconds, or a failed proxy tunnel) it prints ONE sentence, that a proxy probably answered
and to check `HTTPS_PROXY` or ask IT to let the computer reach HOST directly. The agent's own calls in
`AGENT.md` carry `--noproxy HOST --max-time 60` (a first read of a large project can take over 12 s).
Orchestra Bridge 0.14 writes its own copy of `AGENT.md` and checks it byte for byte against the
site's: that parity check fails against this kit until the next Bridge release carries the same
lines.

`Next` on *Test it* and *Set up in VS Code* first checks `GET /v1/agents/{id}` (`last_seen_at`),
advancing when the agent reached the service during that screen, or showing a one-sentence remedy
with a `Continue without checking` button. While *Start the agent* is open and
`document.visibilityState === 'visible'`, a 3-second check polls `GET /v1/agents/{id}` and stops
once the agent is seen, or when leaving the screen, hiding the tab, or closing the dialog.

**What an agent may do is kept on the agent, and a new credential carries exactly that**
(kittrial-5bb.208). The agent record holds its `scopes`: written when the agent is made
(the list asked for, or the default four) and changed only by a renewal that sends a
`scopes` list. With no list in the body, which is what "Issue a new secret" on the agents
page sends, the new credential carries the record's scopes, in the order they were given.
Before this a renewal with no list carried the default four whatever the agent had, so a
read-only agent became a writing one when its owner clicked "new secret", and an agent
with all six lost `proposals`. **No credential decides anything**: not the newest that
works, and not a revoked or expired one (an earlier fix read the newest credential, and a
revoked one that was wider then seeded the next renewal once nothing worked).

- A `scopes` list sets what the agent has from then on. One that asks for nothing the
  agent has not got is taken from the agent's account or from a superuser (who may so
  narrow somebody else's agent); one that asks for more is taken only from the agent's
  own account, the one caller who could have made the agent with those scopes, and is
  refused with `403` from anybody else ("This agent has read. Only its own account may
  give it more (asked for beyond that: reviews, tasks)"). Scopes that were widened and
  the credential revoked afterwards stay widened: revoking a credential does not change
  what the agent has; a list does.
- `scopes` must be a list of scope names: anything else, and a name that does not exist,
  is `422` before any other answer (a number or `true` used to answer `500`, and an object
  was read as its keys). A name given twice counts once; an empty list is no list. A body
  field the route does not take (it takes `label` and `scopes`) is `422`, as when an agent
  is made.
- Both agent and project worker credentials validate scopes this way. `label` is optional
  text of at most 64 printable characters; numbers, objects, control characters and longer
  labels are `422`. A malformed **stored** agent scope value (non-list, unknown name or
  duplicate) is unknown, never inferred from credentials. Its account can repair it by
  choosing a valid explicit list; a superuser cannot widen unknown scopes.
- **An agent made before the record kept its scopes** has none. While its working
  credentials all allow the same, that list is **inferred, not confirmed**
  (`scopes_source: "inferred"`). Expiry or revocation may have left only an unintended
  credential working: check the list before confirming it. Only the agent's own account
  may confirm it by plain renewal, storing the list as `set`; a read writes nothing.
  A non-owner's plain renewal is `409` with `detail.scopes_needed: true` and asks for
  the owning account to confirm it. Explicit equal, narrower or wider lists from a
  non-owner are `403` while scopes are inferred or unknown. An older record
  already carrying `scopes_source: "inferred"` has the same confirmation rule. When none of its
  credentials works, or they do not all allow the same (which is what an agent looks like
  that was renewed from the page before the fix: the credential it was made with, and a
  newer one with the default four), **nothing is guessed**: `scopes` is `null`,
  `scopes_source` is `"unknown"`, and a renewal with no list is refused with `409` and
  `detail.scopes_needed: true` ("Nothing says what this agent may do ... Send the scopes
  it should have"). Never the default four, never a credential that no longer works. A
  list is taken from the agent's own account
  only. On the agents page the card says so, and "What it may do" offers the choice with
  reading ticked alone.
- `GET /v1/agents/{id}`, the list, and the agent's own `GET /v1/agents/me` carry `scopes`,
  `scopes_source` (`set`, `inferred` or `unknown`) and `scopes_differ`: the different
  scope lists of the agent's working credentials when they are not all the same, else
  `[]`. Each entry of `credentials` carries its `scopes` and `working` (an expired
  credential is not `revoked` and does not work).
- **The agents page**: the card says what the agent may do and where that is known from
  when it was inferred, and how many working credentials allow something else. Under
  "What it may do" each credential is listed with what it allows and can be revoked
  there, and the agent's account sets the scopes with tick boxes; saving issues a new
  secret that carries them (a superuser can untick, and cannot tick what the agent has
  not got). A credential the agent already holds keeps what it allows until it is
  revoked. For inferred or unknown scopes a superuser sees a sentence asking the owning account to
  choose, rather than an unusable Save form. Superusers can filter their already-authorized
  list to agents with inferred or unknown scopes. A new page used with an older service
  that omits scope metadata says so and asks the user to check the new credential's scopes;
  it does not promise that a plain renewal preserves scopes the page cannot know.
- **Editing another account's agent** (kittrial-5bb.355): the project list offers only the
  projects that agent's OWNER may be granted; every other project the viewer can see is
  listed greyed with "OWNER is not a member of PROJECT: add them under the project's
  Members first", linking to that project's People page when the viewer may manage
  it. The page learns this from `owner_grantable_projects` on the agent read: the owner's
  live memberships (everything when the owner is a superuser), intersected with the
  projects THAT reader can see, so the answer never reveals a project the reader cannot
  see. Only the agent's owner or a superuser can edit an agent, as before.
- **A coordinator's AGENT.md** (kittrial-5bb.387, kittrial-5bb.521): the agent read carries
  `coordinates: [{project, effective}]`, the agent's coordinator grants in projects its
  owner is a member of and whether each has effect now, and `coordinate_grantable_projects`,
  the sorted list of unarchived granted project IDs where the signed-in caller may newly
  grant this agent coordination in the set-up wizard (`PUT /v1/projects/{project}/agents/{id}/coordinator`:
  the agent is enabled, the agent's owner is a member of the project with `coordinator` or
  `owner` role or as a superuser — the same owner-member rule as `coordinates` — the agent
  does not already hold an effective grant there, and the caller holds `project.admin`).
  Because both `coordinate_grantable_projects` and `coordinates` require the agent's owner
  to be in the project's memberships, a superuser owner who is not a member of the project
  grants on the project's Agents page only, and the set-up wizard still writes
  the worker's files until the owner is added as a member of the project. Only the agent's
  owner, or a superuser, signed in as a person can read `GET /v1/agents/{id}` and
  `GET /v1/agents` (another person receives `404` on `GET /v1/agents/{id}` and sees only
  their own agents on `GET /v1/agents`; a credential receives `403` on both), while
  credential self-reads (`/v1/agents/me` and `/v1/agents/me/next`) receive
  `coordinate_grantable_projects: []` and no `coordinates` field. In the set-up
  wizard, when `coordinate_grantable_projects` is non-empty and the agent does not yet hold
  an effective coordinator grant, the role screen offers `Coordinator of <project>` choices
  and an explicit `Make coordinator of <project>` button that calls the existing `PUT` route
  and re-reads `GET /v1/agents/{id}`. The set-up wizard writes the coordinator's
  `.orchestra/AGENT.md` for an agent with an effective grant (guidance first, never claim a
  worker task, then deliveries awaiting review, approved work awaiting integration,
  checkpoints addressed to it, quiet lanes and lanes whose set wake time came due, with
  the coordinator routes), and its setup
  prompt names the extension's coordinator role; every other agent gets the worker's
  AGENT.md, unchanged. web/js/agentSetup.js exports the text for Orchestra Bridge.
- An agent may hold at most 20 credentials **that still work**; revoked and expired ones
  are not counted (counted, an agent could not be renewed a twentieth time). Of those
  that no longer work **the newest 5 are kept** per agent, as the short history the card
  shows, and older ones are deleted from the state whenever a credential of the agent is
  issued or revoked or the agent is disabled; an agent read never carries more than the
  working ones and those 5. What is lost is the record of an old credential (its label,
  scopes, when it was made and last used). That it was issued and revoked, by whom and
  when, remains in the shared audit tail of the newest 10,000 entries. This is a fixed
  service-wide cap, with no per-account quota or configurable retention. Committed metadata events
  `agents.credentials.issued` and `agents.credentials.revoked` name `agent_id`,
  `target_credential_id`, `credential_scopes`, `scopes_before`/`scopes_after` and their
  sources, alongside the acting account, request ID and time. Each successful issue
  or first revocation leaves one event, including scope changes in that event. Revoking
  an already revoked credential returns success without a second revocation event. Its route still
  saves the state and, when keyed, commits an idempotency receipt: an earlier failed save can have
  left the revocation only in memory, and this retry must be able to persist it. An exact replay
  adds neither a route save nor another receipt. These events contain no
  labels, secrets, token hashes or working directories. Pruning credentials does not
  remove their audit entries; retention eventually does. HTTP disable events
  (`agents.disable`, `agents.update` with `enabled: false`, `accounts.disable`) include
  `agent_ids` and `target_credential_ids`, captured before revocation/pruning.
  These events have no project ID: project-filtered HTTP audit reads do not expose
  them. They are available only in the private service state; no new audit-read
  permission or endpoint is implied. On `accounts.disable`, `agent_ids` names only agents
  with classified live credentials and `owner_agent_ids` separately names every owned agent.
  "Newest" is by the host clock at issue, so after a backward clock
  step a newer dead record can be deleted before an older one; nothing but that short
  history depends on the order.
- Issuance saves its state before committing the idempotent replay receipt. A failed
  state save restores the agent, credentials, token indexes, pruning and committed
  metadata before returning an error with no secret. Earlier pending state and refusal
  audit remain. A crash before the state save or between it and receipt commit leaves
  an in-progress keyed request (`409` on retry), never a successful replay for a
  nonexistent credential. If state was saved, a later receipt failure keeps that
  durable credential and the reservation; its one-time secret cannot be recovered.
  Investigate the outcome before deliberately issuing a replacement with a new key.
- Revocation saves before its replay receipt too, but a failed state save **keeps the
  credential revoked in memory**, answers failure, and marks pending state. Immediate
  authentication with that secret is refused; the next successful save persists the
  revocation. A service restart before that save can lose the pending revocation, so
  the failed response does not claim durable revocation.
  A same-key retry after a failed state save can finish saving that revocation without
  a second revocation event. A refused revoke leaves only its refusal audit pending
  if that audit could not be saved; it does not mark already saved state as unsaved.
- Ordinary mutation routes retain receipt-before-state-save ordering. After a failed
  save (`500` for a write error or `503` for a lock timeout), a same-key retry replays
  their recorded answer (agent creation returns `200` without its one-time secret;
  other routes retain their original success status). This replay records the in-memory
  operation, and does not by itself prove the state file survived a restart. Credential
  issuance and revocation use the stricter state-before-receipt boundary described above.
- The new agents page requests 20 cards at a time with `limit`, `cursor` and
  `unconfirmed=true|false`. Filtering is applied on the service before building the
  bounded card response; Previous/Next controls fetch one page at a time. An existing
  client requesting `/v1/agents` without those parameters retains the full-list response.
  Each paged response's `multiple_owners` flag describes the caller's whole visible
  roster, independent of the page and scopes filter.
  The owning account's Save form and confirmation, and Set up folder confirmation, say when issuing a
  secret will confirm inferred scopes as stored scopes.
- To measure the agents page, open the browser's Network panel and inspect
  `Server-Timing` on the successful, authenticated `GET /v1/agents?limit=20`
  response. The header reports milliseconds for `claiming` (the claiming setting),
  `work` (the work snapshot) and `own` (the own-task projection). Each phase sums
  distinct projects that passed the caller's live read checks. The header also shows
  its reader the number of agent cards and authorized projects for that page.
  Timing is available on paged 200 responses only.
- The agents page reads its projects' queues directly from the tracker's Dolt server (kittrial-5bb.592): one
  read-only `dolt sql` process per request, for the projects with a usable `.agent-page-index.json`, and the
  `work` path for any other. A project read the `work` way makes the response `complete: false`, and the page shows
  a notice. The direct read is Linux-only. Its tables and row shape are pinned to bd 1.2.2 with Dolt 2.2.0 by
  `tests/test_agent_page_direct_contract_592.py`. Before upgrading either, run that test against the new version;
  if it fails, set `"agents_page_direct_read": false` in `deployment.private.json` (every project then takes the
  `work` path, slower but complete) until the read is re-measured.
- The carried `agents.renewal-keeps-scopes` revision 3 proposal's `expected_sha256`
  identifies the accepted canonical revision 2 record
  (`382ef27503f577919935912952151d5b16576db13b44ec1827d183306fa63cd7`),
  rather than the previous unaccepted revision 3 file. Carrying a proposal does not
  accept it, integrate it, or verify a live deployment.
- **Rolling back** to a kit before this one: the older kit ignores `scopes` on the agent
  record and counts every credential record, working or not, toward its limit of 20. An
  agent that holds 20 or more records (possible here: up to 20 that work and 5 that do
  not) cannot be renewed under the older kit until records are revoked and removed by
  hand; and the older kit gives the default four to every renewal from the page again.
  Rolling back to a kit that predates the `'records'` scope (slice 5, kittrial-5bb.213)
  makes that older kit treat a stored or credential `'records'` scope as an unrecognized
  scope name and therefore read the agent's scopes as `unknown` (`scopes_source: "unknown"`,
  `scopes: null`) until the owning account sets an explicit scope list recognized by that
  older kit.

The
agent then calls `GET /v1/agents/me` and `GET /v1/agents/me/next` with its credential as a
bearer token (`Authorization: Bearer <agent-secret>`); every other project route works as
before, capped at the owner's live role and the agent's granted projects. A grant may
only name a project the owner can open, including when a superuser edits somebody
else's agent. The refusal is a `404`, and its sentence now depends on what the caller
can already see (kittrial-5bb.355): a caller who cannot see the project gets the plain
`Project not found`, while one who can see it (a superuser, or a member of that project)
gets the same `404` with "`OWNER` is not a member of `PROJECT`: add them under the
project's Members first" - the rule is unchanged, only the sentence is clearer. Set
`--public-url https://<HOSTNAME>` (a plain address: an http or https
URL with a host, an optional port and a path of letters, digits, `. _ ~ - /` and `%XX` escapes; anything
else is refused at start in one sentence, because the address is copied into commands people run;
kittrial-5bb.360) so the setup and
resume snippets carry the real address. Attention is computed at read time only: the
service runs no scheduled job, poller or timer, and the owner resumes the agent
manually.

Attention re-authorizes every granted project with the same live check the task routes
use before it reads anything, so a project the caller can no longer open (the owner
was removed, or the grant was narrowed) is skipped instead of leaked. Each project is
read through one current-work snapshot reused by every agent in this request.
The endpoint backend pays one `work` command per page of 100 rows, up to its page
bound; there is no additional `bd list` or owner-filtered read. Counts include every
row read, while claimable suggestions and the final action list have separate caps.
`truncated` reports any of those bounds, including an incomplete queue walk.
My work retains its existing short principal-specific queue cache; its agent cards
reuse that queue and add no read. Standalone agent attention reads stay fresh on
each request. Authority is checked live in both cases.

A project owner or admin governs which agents may work in their project without
holding `agents.manage` and without seeing anything the agent's own owner keeps
private. `GET /v1/projects/{id}/agents` lists the agents whose grant names the project
(id, name, owner, `last_seen_at`, `enabled` only, never `working_directory` or
`working_directory_hidden`), `GET /v1/projects/{id}/agents/{agent}` returns one of
them, and `DELETE /v1/projects/{id}/agents/{agent}` removes the project from that
agent's grant with an audit record naming the project and the acting user. Which of
them coordinates the project, and the routes that give and take that, are in
"Coordinators: a role, and a grant that lets an agent approve" above. An agent that
is not granted the project is reported exactly like a nonexistent id: both routes answer
`404` with the same `Agent not found` message, so a project owner cannot probe the wider
registry. Removal
takes effect on the agent's next request: the credential is refused (`403`/`404`) on
that project's routes and the project drops out of `/v1/agents/me/next`. It revokes
nothing else - the agent is not disabled, keeps its other projects and credentials,
and its own owner keeps every other control.

The removal is therefore **not sticky**, and that is the owner's settled decision rather than
an open question. It drops one project from the grant; it does not mark the agent as barred
from the project. The agent's own owner still administers the agent and can add that project
back immediately while they are still a member of it - the same live grant checks apply as
for any other grant, and the project owner gets no notification beyond the audit record. On
2026-09-29 the owner resolved whether a project owner may block a re-grant (kittrial-5bb.46
comment `01a0eea4-48b0-7045-855b-28299dfe7143`, "leave as is"): the revoke **stays
non-sticky**, the agent's owner may re-grant while still a project member, and **no blocking
state is added**. The control for an untrusted member is removing that member from the
project, not barring the agent from being re-granted.

Revoke an agent credential, disable the agent, disable the owner or remove the
owner's project membership and the agent stops on its next request. The
agent's disable action revokes every credential; enable restores none, so issue a
new credential after enabling. This is the settled personal-agent decision from
2026-09-27 (design decision `01a0e2f2-569c-7d03-94ee-36b8dd61940a`).
The `working_directory` hint is returned only to the owner or a superuser. The browser
screens that display the directory and the copyable resume prompt are
kittrial-5bb.20 and consume these JSON responses; they are not part of this service
build.

## 7. Secrets, rotation and redaction

- Password verifiers are stored with memory-hard `scrypt`; plaintext passwords,
  reset values, session cookies and bearer tokens are never stored or logged.
- TLS keys, the password used at bootstrap and issued worker secrets live in
  `<RUNTIME_ROOT>/secrets` or the operator's secret store, never in Git.
- Rotate deployment secrets and revoke all sessions/credentials if compromise is
  suspected. Disabling an account immediately revokes its sessions and credentials.
- Audit events record time, request id, authenticated user id, project, action,
  outcome and a short redacted reason. They never contain request bodies,
  `Authorization` headers, cookies, passwords, reset values or attachment content.

### Clock jumps and time-based expiry

Every place that ages or deletes by time, and what an accepted clock jump does to it:

| Item | Clock | Can a jump re-execute an effect? | Security direction |
|---|---|---|---|
| Journal tombstones (`http_authority`) | confirmed timeline (`aged_from`, `jump_credit`) | No (within the retry contract) | n/a |
| Journal receipt reclaim, uncertain expiry | raw, only when not suspect | No: worst case `rc=2` refusal | n/a |
| HTTP idempotency records and committed results (`RecordStore`) | confirmed timeline (`expires_confirmed`) | No: a retry replays or is refused | n/a |
| Sessions (idle and absolute), worker credentials, reset tokens (`http_auth`) | monotone `max(raw now, RecordStore high_water)` **and** raw real lifetime (`issued_raw` / `last_used_raw`) | No | A forward jump expires existing ones **early** (safe; log in again or re-issue). A backward step, including one that corrects a forward jump, can never revive an item that has already expired: `high_water` never decreases and every auth observation persists it, even a rejection. Because the floor stays ahead until the raw clock passes it, each item also carries its raw issuance (and raw last use) stamp and expires when **either** clock reaches its lifetime, so a pinned floor cannot stretch a real session idle/absolute, credential or reset lifetime |
| Auth clock observation (`RecordStore.monotonic_now`) | raw, persisted as `high_water` | No | Not an expiry by itself. Every observation that advances `high_water` is one record-store write transaction, so each authenticated request performs at least one (accepted at office scale; see the cost note) |
| Login throttle window (in memory) | raw | No | A forward jump clears it early (a few extra attempts); a backward step keeps it longer (safe) |
| Audit log (`AUDIT_LIMIT`) | count-bounded; timestamps only | No | none |

**Auth expiry uses two clocks.** Every auth decision (login, session/credential
authentication, idle refresh, credential issue, reset issue/redeem, capability checks and
the canonical endpoint's authority descriptor) compares against `max(now, high_water)`
from the service's record store **and** against the item's real age on the raw host clock.
`high_water` is the largest raw clock any observation has seen; it never decreases, and
the observation is persisted even when the decision rejects the request, so a restart
cannot lose the floor. `trusted_now` is deliberately **not** used for auth expiry: while
the clock is suspect it is held near the anchor so a record inside its real window can
still replay, which would keep an expired auth item alive.

An item is expired when **either** clock says so:

* the monotone deadline (`expires_at`, `idle_expires`, `absolute_expires`) is reached.
  This is what stops a backward step from reviving an item, and it is never dropped; or
* its real lifetime has elapsed: `raw - issued_raw >= lifetime`, and for session idle
  `raw - last_used_raw >= session_idle`. `issued_raw` and `last_used_raw` are stored
  beside the monotone stamps for exactly this second comparison.

The raw half is what stops a **forward** jump that is later corrected from stretching a
lifetime. While `high_water` is pinned ahead of the corrected clock every newly issued
session, worker credential and reset value is stamped on that floor, so its monotone
deadline is late by the jump; its real TTL/idle window still expires it on time. An item
issued *during* the error window (when the raw clock itself was wrong) carries that wrong
raw stamp, so its raw age is understated by the jump as well: those items must be revoked
or the floor reset, which is why the operator remedy below covers both.

After correcting a clock that ran ahead, reset the service record store's own floor:

```sh
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> \
    record-store --state <RUNTIME_ROOT>/http-state.json --reset-high-water
```

That sets `high_water` to the corrected clock and clears suspicion while keeping
`jump_credit`, so sessions, worker credentials and reset values issued while the floor was
pinned stop being stamped on it (the same command without `--reset-high-water` only
reports, and prints the record store's clock state — `stats()`, the same shape as
`journal`). **Revoking items issued during the error window is not enough**: it does not
cover items issued *after* the correction (a new login, worker credential or reset), which
are the ones stamped on the pinned floor and stretched by the jump - the clock must be
reset. For completeness also revoke the sessions, worker credentials and reset tokens
issued *during* the error window, and run the operation-journal equivalent
`python3 admin.py --root <RUNTIME_ROOT> journal <PROJECT> --reset-high-water` for each
project.

`record-store` requires both the state document and its record store to exist and opens
them without creating anything: a mistyped `--state` path is refused with a non-zero exit
and a message naming the missing path, and it never creates the directory or an empty
`<state>.records.sqlite3`. (It used to create both and report success, leaving the real
store pinned.) The record store is created by the HTTP service itself.

A **backward** clock step is not symmetric, and the bound below is what the monotone floor
can and cannot promise. Because `high_water` never decreases, an item that is still live
when the host clock steps back by `B` is not revoked — but its remaining lifetime is
extended by up to `B`. The monotone clock stays frozen at the pre-step floor until the raw
clock catches up, and the item's raw issue/last-use stamp makes its real age look `B`
smaller, so both halves of the expiry check move later by the same `B`. Measured on the
monotone-clock review probe: a 12 h session used every 20 min died at real +18 h after a 6 h
backward step, i.e. 6 h after its 12 h absolute lifetime. A clock that keeps stepping
backward — a bad time source, a VM snapshot restore, or an operator correcting in the wrong
direction — can therefore keep a still-live session, worker credential or reset value alive
for as long as each step stays ahead of its idle or absolute deadline, and a use during the
backward window restarts the idle window from an earlier raw stamp. Two things bound the
exposure: a backward step never *revives* an item that has already expired on either clock,
and once the raw clock is correct and stable every item expires at its real lifetime. With
no trustworthy monotonic time source the kit cannot beat that step-sized bound; if the host
clock is known to be unstable, revoke sessions and worker credentials and re-issue them once
it is stable. `--reset-high-water` is the remedy for a corrected **forward** jump, not for a
backward step.

Correcting a clock that ran **behind** (a forward step) extends nothing: it clears the
login throttle window early and expires sessions and credentials that were already past
their lifetime. The login throttle window (in memory) is a rate limit, not an item expiry,
so it stays on the raw clock — a backward step only lengthens it, and a forward step clears
it early.

**Cost note (accepted at office scale).** Persisting the monotone floor means every auth
observation that advances `high_water` is a record-store write transaction, and one
authenticated request observes at least once (a session/credential authenticate plus the
authority check). That is acceptable for a single office service with a per-process lock;
a materially higher request rate would need the floor held in memory under the same
single-writer discipline, with the same persisted-on-rejection rule.

## 8. Backup, restore and rollback

Back up, in one coordinated snapshot:

1. the canonical coordination database and its sidecar, **and each project's
   operation store** `<PROJECT>/.http-operations.sqlite3` — `admin.py backup PROJECT`
   captures all three together (Dolt via `bd backup`, the coordination sidecar, and a
   consistent `sqlite3` backup-API snapshot of the operation store in
   `<RUNTIME_ROOT>/backups/<PROJECT>.http-operations.sqlite3`, converted to
   `journal_mode=DELETE` so it is one self-contained file with no `-wal`/`-shm`),
2. this service's `--state` document (accounts, membership, revocation state and
   audit) **and its record store** `<state>.records.sqlite3` (HTTP idempotency
   receipts and committed results).

The two SQLite stores run in WAL mode, so never copy the bare `.sqlite3` file of a
live store with `cp`: committed pages may still be in the `-wal` file. Take a
consistent copy with the SQLite backup API instead — `admin.py backup` does this for
the operation store; for the record store (or any store taken outside `admin.py`),
stop the service or use:

```sh
sudo -u <SERVICE_USER> python3 -c "import sqlite3,sys; s=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" \
    <RUNTIME_ROOT>/http-state.json.records.sqlite3 <BACKUP_DIR>/http-state.json.records.sqlite3
```

Take the state document and its record store in the same service stop (or back to
back, state document first) so they describe the same moment. Encrypt off-machine
copies, restrict the key to the backup owner, and define retention before rollout.
Restore drill on an **isolated** deployment:

```sh
sudo systemctl stop orchestra-http
sudo -u <SERVICE_USER> install -m 0600 <RESTORED_STATE> <RUNTIME_ROOT>/http-state.json
sudo -u <SERVICE_USER> install -m 0600 <RESTORED_STATE>.records.sqlite3 \
    <RUNTIME_ROOT>/http-state.json.records.sqlite3
sudo -u <SERVICE_USER> rm -f <RUNTIME_ROOT>/http-state.json.records.sqlite3-wal \
    <RUNTIME_ROOT>/http-state.json.records.sqlite3-shm
sudo -u <SERVICE_USER> python3 -m json.tool <RUNTIME_ROOT>/http-state.json > /dev/null
sudo -u <SERVICE_USER> python3 -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('PRAGMA quick_check').fetchone()[0])" \
    <RUNTIME_ROOT>/http-state.json.records.sqlite3      # ok
# a project, including its operation store, is restored into a NEW project name:
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> restore-new <PROJECT> <NEW_PROJECT>
sudo systemctl start orchestra-http
curl -fsS http://127.0.0.1:8443/healthz          # {"service":"orchestra-office","version":"...","build_id":"...","status":"ok"}
```

A state put back this way is a new file, so when it holds fenced credentials (kittrial-5bb.607) the service
suspends them at its next start: with the service stopped again, run `admin.py fenced-credentials confirm`
or `revoke` (section "Fenced credentials" above).

`restore-new` validates the operation-store snapshot first (read-only open,
`PRAGMA quick_check`, the `operations` and `meta` tables) and refuses a corrupt
snapshot before it creates the destination project, runs the Dolt restore or writes
any coordination file. The restored store replaces any stale `-wal`/`-shm` sidecars.
Without the record store the service starts with an empty receipt set (a lost-response
retry then falls through to the operation store, which still replays or refuses it).

After restore, verify hashes, revocation state, memberships and audit continuity,
then cut over explicitly. Rollback is the previous pinned kit revision plus its
matching state snapshot; restore both together. A state document whose
`schema_version` is not understood fails closed at startup rather than guessing.

### Operation journal recovery (idempotency receipts)

Each project keeps its idempotency receipts in `<PROJECT>/.http-operations.sqlite3`: a
SQLite database (stdlib `sqlite3`, WAL mode, one transaction per keyed mutation) with
one indexed row per identity. Revision 7 replaced the older whole-document
`<PROJECT>/.http-operations.json`, whose read/modify/rewrite cost grew with the journal
and whose byte budget could drop a live record.

The legacy document is imported **in the same transaction that creates the schema**,
guarded by a persisted `meta['legacy_migrated']` marker that is checked on every open.
A crash between schema creation and the import therefore leaves either the untouched
`.http-operations.json` (the transaction rolled back) or a fully migrated store; the
next open finishes the migration rather than silently ignoring the still-present JSON.
Only after the commit succeeds is the document renamed to
`.http-operations.json.migrated` (kept for audit; the import happens once).

The store keeps the same three concepts:

* **live entries** — a *committed* receipt keeps its replayable response for
  `JOURNAL_COMMITTED_RETENTION_SECONDS` (default 1 day); an *uncertain* reservation
  (`in_progress`/`unknown`) stays live for `JOURNAL_RETENTION_SECONDS` (default 7 days)
  because it may correspond to a committed native write whose outcome was never
  observed.
* **tombstones** — every reclaimed identity becomes a compact row (`state='expired'`:
  operation id, request hash, principal, times) that keeps refusing an exact retry as
  expired. A tombstone ages on the *confirmed timeline*: it records
  `aged_from = reclaimed_at - jump_credit` and is removed only when
  `aged_from < now - jump_credit - JOURNAL_TOMBSTONE_SECONDS` (default 30 days), i.e.
  when its age excluding every suspect forward step credited since it was reclaimed
  passes the horizon. A clock jump therefore never ages a tombstone out (an accepted
  jump extends retention by its length; an idle gap of more than 24 h, such as a
  weekend, extends it by the gap), and a still-live tombstone is never dropped to
  satisfy the byte or count budget.
* **trusted clock** — `meta` holds `high_water` (the largest raw clock any write has
  seen; it never decreases), `suspect`, `anchor`, `suspect_since` and `jump_credit` (a
  non-decreasing total of every suspect forward step). Every write observes the raw
  clock: a step of more than `JOURNAL_MAX_SKEW_SECONDS` (24 h) since `high_water` makes
  the store *suspect* and is added to `jump_credit` (the first such step records
  `anchor = high_water`; a further big step restarts `suspect_since` but keeps the
  anchor); once the raw clock has run for `JOURNAL_SUSPECT_SETTLE_SECONDS` (1 h) after
  the step the next write clears it; a backward step is never suspect and never
  credited. The trusted clock is `now`, or while suspect
  `clamp(anchor + (now - suspect_since), anchor, anchor + 24 h)` — only the time
  elapsed since the step counts — and decides every replay/expiry question on the read
  and write paths (the HTTP record store uses the same rule). Rows are stamped with the
  raw clock. Receipt reclaim runs only while the store is not suspect, against the raw
  clock; tombstone deletion also waits for a non-suspect store and uses the confirmed
  timeline above.

  *Effect.* After an idle weekend the first write is suspect for one hour, with the
  trusted clock held near the anchor, so an old receipt may still replay instead of
  being refused (harmless); then normal operation resumes without an operator. **While
  consecutive writes stay more than 24 h apart the store stays suspect**: reclaim
  pauses and old receipts keep replaying until two writes fall within 24 h and an hour
  passes. During a genuine forward jump (for example +8 days) a 60-second-old receipt
  replays and an uncertain reservation keeps reporting `124`.

  *Residual risk.* A jump that persists for longer than the settle hour is accepted:
  receipts still inside their real window can then be compacted to tombstones, so an
  exact retry is refused as expired (reconcile and use a fresh `operation_id`); no
  tombstone inside the retry horizon is deleted and nothing is re-executed. **A jump
  that is later corrected keeps the store suspect for about the length of the jump**
  (`high_water` is left in the future; the trusted clock stays at the anchor and
  reclaim pauses), and a repeat of the same jump would not be detected again, until
  `--reset-high-water` (below). A clock step of 24 h or less is not suspect and not
  credited, which is why the client retry contract (section 6) is the horizon minus
  24 h and holds only while the total uncredited forward clock error stays below 24 h.

  *Sparse projects.* A project whose writes are always more than 24 h apart credits
  every gap, so its `jump_credit` grows at about real time and its few tombstones
  effectively never age out. This is safe (one small row per identity) and ends as soon
  as writes fall within 24 h of each other.

An exact retry inside its window replays the committed response or reports `124`
uncertainty; outside it (or after reclaim) it is refused as expired with `rc=2`. It is
never re-executed.

**Retention is by time only.** A committed receipt is never compacted, deleted or
otherwise evicted while its window is open, whatever the store's size; the byte budget
(`MAX_JOURNAL_BYTES`) and the advisory tombstone size (`JOURNAL_TOMBSTONE_LIMIT`) are
**reported**, never enforced by eviction; the tombstone count never stops reclaim and
never blocks a write (tombstones age out by time only). The one admission bound is the live-identity count (`JOURNAL_LIMIT`): when the
store genuinely cannot hold one more live identity the mutation fails closed with `124`,
the transaction is rolled back so the pre-existing store is untouched, and no effect is
attempted. `stats()` reports `live_bytes`, `tombstone_bytes`, `bytes`, `limit_bytes`
(`MAX_JOURNAL_BYTES`), `over_bytes`/`over_tombstones`/`over_limit`, `journal_mode` and
`running_totals_match`, plus the clock state `high_water`, `suspect`, `anchor`,
`suspect_since`, `clock_skewed` (= `suspect`) and `trusted_now` as of the call
(`clock_persisted` is the stored row); `stats()['file_bytes']` is the database file's
size on disk. The
store keeps `live_count`/`tombstone_count`/`total_bytes` running totals in `meta`,
updated inside the same transaction as every row write, so a keyed operation never scans
the table and latency does not grow with the store's size. Tombstone ageing is a
range scan on the `(state, reclaimed_at)` index, and schema upgrades (columns,
backfill, indexes, clock state; schema 5 in this revision) run once, atomically, on the
first open by the new code, never on every open. Each row also carries the
directed `actor`, the canonical `route` and the precomputed `replay_until`/`expires_at`
timestamps.

The HTTP service's own idempotency receipts and committed canonical results live in a
second SQLite store beside the service state document (`<state>.records.sqlite3`,
`http_auth.RecordStore`, WAL, time-only retention). It keeps its own trusted-clock state
and `jump_credit` in its own `meta` table (the same rules as the journal, mirrored, not
shared rows), stores each record's expiry on the confirmed timeline
(`expires_confirmed = expires_at - jump_credit` at write time), and treats a record as
expired, or deletes it, only when `expires_confirmed < now - jump_credit` (clamped
trusted clock while suspect; no deletion while suspect). A clock jump therefore never
ages an HTTP idempotency record or committed result out early. An older record store is
upgraded atomically on open (`expires_confirmed = expires_at`, credit 0). They used to live inside the
`http.json` state document, where the result map evicted by count/bytes and the
idempotency map grew without bound; `http.json` no longer grows with the number of keyed
operations and no keyed operation rewrites it. Back up the two files together: the
state document and the records store.

An operator intervenes for inspection, for a stuck unknown identity, to shorten a
window, or after a genuine clock correction:

```sh
# inspect: per-state counts, tombstones, expired/reclaimable, live/tombstone bytes,
# configured bounds, over-budget flags, journal_mode and file bytes
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> journal <PROJECT>

# compact closed receipt windows now (safe; reclaim writes tombstones, never drops)
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> journal <PROJECT> --reclaim-expired

# override either window for one inspection/compaction (seconds)
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> journal <PROJECT> \
    --retention 604800 --committed-retention 86400 --reclaim-expired

# after correcting a wrong clock: high_water = now and clear suspicion
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> journal <PROJECT> --reset-high-water

# the same recovery for the service record store's monotone auth floor (keeps jump_credit);
# without the flag it only reports the clock state and the state/record-store paths. Both
# paths must already exist: a typo is refused non-zero and creates nothing
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> record-store \
    --state <RUNTIME_ROOT>/http-state.json --reset-high-water

# explicit override after reconciling canonical state: remove a still-live identity
sudo -u <SERVICE_USER> python3 admin.py --root <RUNTIME_ROOT> journal <PROJECT> \
    --prune-before <EPOCH_SECONDS>
```

`--reset-high-water` sets `high_water` to the current clock and clears suspicion; it
never reduces `jump_credit`, so tombstones keep ageing on the confirmed timeline. The
`record-store --reset-high-water` command applies exactly the same rule to the HTTP
record store's monotone auth clock (`<state>.records.sqlite3`), keeping its own
`jump_credit`, and is the remedy that stops auth items issued after a corrected forward
jump from being stamped on the pinned floor. It refuses a state document or record store
that does not already exist (non-zero, creating nothing), so a mistyped path cannot
silently reset a fabricated store instead of the real one. A backward step needs no
reset: it extends a still-live item by up to the step size (the bound in the auth-clock
section above), and shortening that window means revoking the affected sessions or
credentials, not resetting the floor. No
operator action is needed after an idle gap (suspicion settles by itself after an
hour). Use it after correcting a clock that had jumped forward: it re-arms jump
detection and ends the capped-expiry period at once. It removes no identity by itself.
Older stores are upgraded on first open in one transaction. The credit always
starts at 0: schema 4 and 5 stores were never deployed, so no step before the upgrade
is credited. A rev7/rev8 store whose
`high_water` is more than 24 h old starts suspect (`anchor = high_water`) and settles an
hour later like any idle gap. Schema 6 (this revision; from a rev9 schema-5 store or
older) adds `jump_credit = 0`, the `aged_from` column (set to `reclaimed_at` for
existing tombstones) and the `(state, aged_from)` index, which replaces
`(state, reclaimed_at)`; a crash during the upgrade leaves the previous schema intact.

**Upgrade note: the route is part of the operation hash.** From this revision the HTTP
service sends the canonical route with every keyed mutation, so the journal row
records it and `operation_hash` binds it. A mutation journaled by an earlier revision
over HTTP (route recorded as empty), whose result is not in the service record store
(an uncertain first attempt), and retried after the upgrade inside its replay window, is
refused as `Operation identity reused with a different request` (`rc=2`,
HTTP `400`) rather than replayed; it is never re-executed. Upgrade while no HTTP
mutation is awaiting a retry, or reconcile such a retry through a canonical read.

`--prune-before` is the only operation that removes a record without a tombstone, so it
is the only one that can make an exact retry repeat its effect. Reconcile the canonical
task/comment state first, then prune that identity, then let the client issue a fresh
`operation_id`. Every journal command runs under the project coordination lock, so it
cannot interleave with a live mutation; it is a local operator action and is never
exposed over HTTP.

If a project's live identity count exceeds `JOURNAL_LIMIT` inside the receipt windows,
the mutation fails closed with `124` rather than dropping a live identity. The remedies
are to let the windows close (a closed window is compacted to a tombstone and stops
counting as live), to `--prune-before` after reconciliation, or to raise the reviewed
`JOURNAL_LIMIT`. A large byte total is *reported* (`over_bytes`) rather than relieved by
eviction; size is the operator's signal to raise the reviewed `MAX_JOURNAL_BYTES`, move
the store to a larger volume, or shorten the committed window. The store is one local
file inside the project directory: `admin.py backup PROJECT` takes a consistent
`sqlite3.Connection.backup()` snapshot of it (under the same backup lock as the
coordination sidecar) into `<RUNTIME_ROOT>/backups/<PROJECT>.http-operations.sqlite3`,
and `admin.py restore-new PROJECT DESTINATION` restores that snapshot into the newly
created project. `bd backup` itself covers Dolt only, so the snapshot is what makes the
claim in this section true.

## 9. SSH compatibility

SSH and local transports keep their existing actor/config contract and gain no
HTTP roles. HTTP principals are never inferred from an actor string; mapping
legacy actor-owned claims to a stable user id is an explicit migration action in
the pilot phase, not part of this service.

Over SSH the actor is self-declared, so several guarantees hold only where the caller
cannot choose the remote command: the HTTP actor-shape reservation and the operator-only
host commands (`admin.py`, including `requirement-apply` and `void-record`) are enforced by
`endpoint.py`/`admin.py` themselves, and a contributor key with an ordinary service-account
shell can run a different program instead. The forced-command wrapper
(`ssh_forced_command.py`, [confine contributor keys](OPERATIONS.md#confine-contributor-keys-with-a-forced-command))
is what makes the SSH path to `endpoint.py` confined. It also closes the last server-side
launch flag: `--authority-store`, `--authority-lock` and `--require-authority` belong to the
service's own launch command, and the wrapper never passes them, so an SSH caller cannot
reach the HTTP authority path.

The HTTP service's `--backend endpoint` launches `endpoint.py` itself as the service
account; that is host configuration and is unaffected by a contributor's confined key.
Operator host commands still need the service account's shell (a deliberately unrestricted
operator key, or direct host access), which is why `admin.py authorized-keys` prints that
line separately and unconfined.

## 10. Known limitations of this disposable build

- The canonical binding is implemented for the full route surface:
  `EndpointBackend` provides `invoke`, `list_tasks`, `get_task`, `task_history` and
  `list_feedback`, maps task mutations onto `bd create/update` and
  checkpoints/reviews onto the canonical structured `checkpoint`/`review` actions,
  and re-checks authority when it writes the durable idempotency receipt. A
  disposable subprocess test (`tests/test_http_review_fixes.py`) exercises the HTTP
  surface through this seam against durable file-backed canonical state, including
  uncertain-write reconciliation after a restart. Confirming the exact `bd` argv
  against a live pinned runtime still needs a POSIX host with `bd`; this
  workstation has neither.
- **Explicitly unresolved routes.** The jobs alias and artifact-content routes are
  not implemented. `POST`/`GET /v1/projects/{id}/feedback` fail closed with
  `501 not_implemented` on the canonical backend because the dedicated feedback
  stream ships with `kittrial-5bb.13`; the service never substitutes its own store
  for canonical feedback. The task-create `attachments` field is validated and
  bounded, then refused with `501 not_implemented`: nothing of it is kept. Files are
  attached to a task with their own route instead (see "Files attached to a task over
  HTTP", kittrial-5bb.370), so **UI readiness is not claimed** for that field.
- The personal-agent registry, one-time agent credential and the agent REST
  contract (`/v1/agents`, `/v1/agents/me`, `/v1/agents/me/next`, and the
  project-scoped `GET /v1/projects/{id}/agents`,
  `GET /v1/projects/{id}/agents/{agent}` and
  `DELETE /v1/projects/{id}/agents/{agent}`) are implemented and tested. The
  browser screens that render them are kittrial-5bb.20 (served at `/`, see
  section 5).
- The web interface reads `GET /v1/projects/{id}/members`,
  `GET /v1/projects/{id}/worker-credentials` (metadata only),
  `GET /v1/projects/{id}/tasks/{task}/brief`, `GET /v1/projects/{id}/queue`,
  `GET /v1/me/work` and `GET /v1/accounts/lookup?username=&project=`. Over the
  canonical binding the brief maps the canonical `brief --json` read and the queue
  pages the canonical `work` action (bounded; `complete: false` past the bound).
  Canonical task rows from `bd list` carry no review state, so the task list merges
  in the review state from that same bounded `work` projection (one queue read per
  request, shared with the queue). A closed task the projection no longer lists, or
  a row past its bound, has `review_state: null` and no next action, and the list
  reports `review_states_complete: false`; it never guesses "claim" or "deliver" for
  work that may be under review.
- **A row that is not read** (kittrial-5bb.169). The kit does not read a tracker row
  whose JSON nests deeper than 750 levels (`record_json.ROW_NESTING_MAX`; deep
  metadata is enough). The rule is counted, not tried: it is the same on every Python
  (3.10 cannot parse about a thousand levels, 3.13 parses several thousand), and it is
  the rule the endpoint's own readers get with kittrial-5bb.141, from the same
  constant. The service takes an answer of the tracker that holds such a row apart row
  by row, so one such row does not fail the rest -- EXCEPT for the worker-credential
  name rule (kittrial-5bb.221 r2, kittrial-5bb.243): its read of the tracker names
  authors and assignees, and an unreadable row may be the row that holds the name, so
  for THAT read any unreadable row refuses the whole project's read (503
  `unreadable_rows` above), and hiding a row must not free a name. Rows nested up to
  750 levels parse normally and their names count on every reader, that rule included:
  - `GET /v1/projects/{id}/tasks` answers 200 with every readable row. The other is in
    `items` as `{"id", "status": "unknown", "unreadable": true, "malformed": true,
    "error": "Malformed issue row"}`: its id and nothing else of it (not its title,
    which is stored text nobody has read). The answer names it in `unreadable: [ids]`,
    on every page and under every filter. The field is absent when every row is
    readable. The page marks the row "Cannot be read" and says how many there are.
  - An answer that holds a deep element and is not a single row or a clean list of
    rows (text between the rows that JSON does not allow, a deep element that is not
    an object or has no id of a tracker id's shape, such as a deep error object) is
    refused as an answer that cannot be read, as a malformed answer always was.
  - The page, brief and history of that row, and a change or claim of it, answer 409
    `unreadable_row`: "Task ID exists, but its row cannot be read (it is malformed or
    nested too deeply). Ask an operator of the server to repair it." Nothing of the
    row is shown or changed through the service.
  - The review states come from a second read of the endpoint (`work`). An endpoint
    that cannot read such a row itself fails that read; the list is then still
    answered, with `review_states_unavailable: true`, `review_states_complete: false`
    and no review states. With every row readable a failure of that read is an error,
    as before.
  - What still depends on the endpoint: the brief of a READABLE task, the queue and My
    work ask the endpoint's `brief` and `work`, which must themselves cope with the
    row (kittrial-5bb.141). Until the endpoint does, those answer 503 while such a row
    exists; they never answered 500.
  - Repair is on the host (for deep metadata: `bd update ID --unset-metadata KEY`).
- **Reference catalog reads.** The routes are `GET /v1/projects/{id}/references` and
  `GET /v1/projects/{id}/references/{key}`, available to any project member
  (`CAP_READ`). They are the .41 slice 1, kittrial-5bb.66.
  - **Canonical binding:** they map the endpoint's read-only `ref list` and `ref get`.
  - **List query:** `tag` (comma-separated, all must match), `owner`, `state`, `due`,
    `authority` (`repository`, `url`, `attested` or `decision`), `limit` and `cursor`. A bad filter
    is a `422` before any canonical read.
  - **Authority kind:** every listed row and every `record` and `proposed` object
    carries `authority_kind`. An attestation also carries `authority_note`, which
    starts `NOT ACCEPTED.` for a draft; show that sentence wherever the entry is shown.
  - **404:** an unknown key, or an entry left without a record by an interrupted
    propose.
  - **Request bodies, on every route:** a body nested more than 64 levels deep is
    refused with `422` `Request body is not valid JSON`, before any route runs and
    with no operation reserved; a cursor that decodes to such JSON is an invalid cursor.
  - **Telemetry:** the get route runs `ref get`, which the endpoint counts in the
    [reference lookup-miss log](OPERATIONS.md#the-reference-lookup-miss-log). A get of an
    unknown key stores that key's words, a count and two timestamps, and no account. So a
    member with read access writes to that log; it is bounded and never backed up.
  - **In-process backend:** it holds no native records, so its catalog is empty.
  - **Read-only:** there are no HTTP writes; proposals use the client and acceptance
    uses `admin.py reference-apply`.
  - **Untrusted text:** a statement is returned as data and never placed in an error
    body or an audit record.
  - **No web view yet:** when one is added, it must render statements as plain text,
    never through `markdown()`.
- **Requirement records on My work.** A requirement record assigned to the caller is
  left out of `assigned` once it no longer asks anything of them: its newest revision is
  accepted with nothing pending, or its owner withdrew or superseded it
  (`requirement_records.assigned_state`, carried as `requirement_state` on the `work`
  queue row). A first draft, or an accepted record with a newer draft waiting, stays,
  with the Next action "Requirement waiting for acceptance: accept it on the project's
  Requirements page". A record whose ledger cannot be read stays too. The state is read
  from the rows the project's one `work` walk already holds, so it adds no read per row.
  The accepted record is still on the Requirements page and in the task list.
- **`GET /v1/me/work` cost.** On the canonical binding each project costs one bounded
  `work` walk (up to 10 subprocess reads of 100 rows), for at most 50 of the caller's
  projects. The same principal's read of a project is reused for 20 seconds
  (`EndpointBackend.READ_CACHE_SECONDS`, in memory, bounded to 2048 entries), so
  repeated page loads do not re-export every project. A principal's own successful
  write drops their cached reads of that project, so their action shows at once.
  Authority is never cached:
  each project is re-authorized on every request, so a removed member loses it at
  once; only the task data may be up to 20 seconds old on My work. My work then adds
  at most `ME_WORK_DETAIL_MAX` (10) canonical `brief` reads per request, one per task,
  for the rows the `work` projection leaves blank (see "Agent prompts on My work"),
  cached the same way.
  The cache key is the principal (user id and credential id, so an agent never reads
  its owner's entry or the reverse), the project and the read kind.
- **Task list cost.** On the canonical binding one task-list page needs the project's
  `bd list` snapshot plus the review states from the bounded `work` walk (up to 11
  subprocess reads). Both are reused by the same principal for the same 20 seconds
  (one cache shared with My work), so paging, filtering and reloading cost nothing
  more until the entry expires; the principal's own successful write (claim, deliver,
  review, edit, membership change) drops their entries for that project at once, and
  another person's write shows up within 20 seconds. The queue and brief always read
  fresh.
- **Agent prompts on My work.** `GET /v1/me/work` also returns `agent_prompts`: one
  copyable prompt per agent the caller owns, built by `agent_prompts.py` from the same
  queue data, limited to the projects that agent is granted, grouped by project and
  tailored by the caller's live role there
  (approvers: reviews and re-reviews with revision, commit and contribution id,
  approved-but-not-integrated, blocked, unclaimed P0/P1 and stale claims, i.e. claimed
  with no recorded activity for 72 hours or more; workers: changes requested with the
  pending request item ids where the backend knows them, their claimed and delivered
  tasks, claimable tasks; viewers: a read-only status summary that tells the agent not
  to change anything; an agent with no granted project, or none its owner can still
  open, gets only a short "no projects yet; grant one on My agents" note, `kind:
  "empty"`, with no action list). My agents has a "Grant a project" form per agent.
  At most 25 items, then "and N more". Every prompt carries its
  snapshot time, tells the agent to fetch its own list first (`/v1/agents/me/next`
  with `curl -K` and its per-agent file) and, for items that concern the owner rather
  than the agent, to compare with `/v1/projects/<id>/queue` and
  `/v1/projects/<id>/tasks?status=active`; to report every difference before acting;
  to re-check each item's brief before acting; and it states that titles are labels
  written by other people. Titles and names appear only as quoted labels (control
  characters and line breaks removed, every quote-like character, typographic and
  fullwidth included, turned into an apostrophe, at most 60 characters); ids are passed
  through only if they look like ids. The server address in a prompt is `--public-url`,
  or the `<ORCHESTRA_SERVER_URL>` placeholder when none is set; it never comes from the
  request's `Host` header. No prompt contains or asks for a secret. On the
  canonical binding the `work` projection gives counts but not pending request ids,
  review times or checkpoint state. My work fills them from one canonical `brief` read
  per task (`EndpointBackend.task_detail`) for at most `ME_WORK_DETAIL_MAX` (10) tasks
  per request, highest value first: the caller's own changes-requested tasks (pending
  request item ids; the brief lists up to five, and the prompt says "5 of N" when there
  are more), contributions awaiting the caller's review (waiting since the revision
  was delivered), the caller's own claimed tasks and then other claimed tasks where the
  caller approves (blocked when the latest checkpoint lists unresolved items). Rows past
  the bound still say "read the task brief" and "wait time unknown" and are not marked
  blocked. My work rows show "Blocked" when the latest checkpoint lists unresolved
  items, "Blocked?" when an explicit blocking count could not be read
  (`blocking_unknown`; a null count is not "not blocked"), and the open request ids
  where known. An agent whose work read failed or was incomplete stays in the
  "Your agents need you" panel: the `error` and `unknown` states are never shown as
  idle, and the defensive `not-computed` state reads as unknown, not as
  "Could take more work".
- **A per-agent limit on claimed, undelivered tasks.** Each personal agent carries
  `claim_limit` on its record: a whole number from 1 to 50, default 1, editable by the
  agent's owner on My agents and with `PATCH /v1/agents/{id}` (`422` outside the bounds,
  naming the field and the range). An agent may LOWER its own limit, and only lower it,
  through `PATCH /v1/agents/me` with the one-field body `{"claim_limit": N}`: N is a whole
  number from 1 up to the value the agent holds now (`422` outside the bounds), and a raise
  above the current value is refused `403` with a sentence naming the owner's account or a
  superuser and the My agents page. The agent's own route takes its identity from the
  calling credential, never from the body, so it can only ever change the caller's own
  record. The claim route
  (`POST /v1/projects/{id}/tasks/{task}/claim`) refuses a NEW claim while the agent
  already holds that many unblocked tasks that are open or in progress with review state
  `none` or `changes-requested`, or while its total undelivered claims (including blocked
  tasks) have reached the hard cap `claim_limit + 3`; the refusal is a `409` whose
  sentence names the limit, the hard cap (`claim_limit + 3` including blocked tasks) and
  the held tasks, with `claim_limit`, `hard_cap`, `held`, `blocked` and `held_readable`
  in its detail, and it carries the
  same bounded `candidates` fall-through an ordinary held refusal carries. Claims made
  under a `<agent>/<label>` sub-label resolve to the owning `<agent>` record and count
  together with `<agent>`'s own claims against its `claim_limit` and `hard_cap`. For a
  claim or self-assignment of a task already assigned to the agent or its sub-label,
  a fresh read under the per-agent lock establishes the current assignment. The
  lock also covers the holder's own release, owner claim releases
  (`POST /v1/agents/{id}/release-claims`), and assignment writes for the expected
  losing holder (including when a coordinator self-assigns a task held by another
  agent). The limit check passes without reading the held set
  for an already-held task, and the tracker still decides whether the operation
  is valid. For a new claim, a failed held read refuses it.
  If any project's held read reports an incomplete result, one unknown row is
  added to the active and total counts. Delivered work (awaiting review or beyond)
  stays outside the count. A person's own session actor is exempt from the limit.
  The limit check applies only to HTTP claims and agent self-assignments. Host
  and principal-bound SSH starts use the native bd update
  ([`bd_dispatch`](../endpoint.py#L3707-L3708)).
  The SSH wrapper prepares the endpoint launch with project and principal bindings
  ([`endpoint_argv`](../ssh_forced_command.py#L325-L334)). HTTP PATCH accepts the statuses
  `open` and `closed`, and HTTP clients claim through the claim route.
  A task whose latest checkpoint left an open blocker or dependency does not count
  against `claim_limit` itself: the documented order sends a lane the checkpoint left
  stuck on to other work, and that order has to be possible to follow. Blocked tasks DO
  count against the hard cap `claim_limit + 3`, so an agent cannot lift its own limit
  without bound by writing blocker checkpoints on its own claims. A held task the agent
  releases (`POST /v1/projects/{id}/tasks/{task}/release`, kittrial-5bb.301, including a
  claim held under one of its `<agent>/<label>` sub-labels) stops counting at once, which
  is the other half of the refusal's "Deliver or release one". When an authorized
  person or coordinator agent assigns work to another agent
  (`POST /v1/projects/{id}/tasks/{task}/assign`), the receiving agent's claim limit
  and hard cap do not apply. Both limits apply when an agent uses that route to
  assign a task to its own actor or `<agent>/<label>` sub-label.
  `GET /v1/agents/me/next` reports the limit, `hard_cap`, how many it holds (`held` and
  `blocked`), how many are left (`available`, bounded by both `claim_limit` and the
  `claim_limit + 3` hard cap) and `raise_by` (who may raise it: the owner's account or a
  superuser on the My agents page). It uses the same rules for counting known held
  rows. The view reports zero available when the read is incomplete. The claim
  calculation above can still allow a new claim on a returned partial snapshot.
  `GET /v1/agents/me` is a polled
  whoami and stays cheap (kittrial-5bb.303): it answers from the agent record only
  (identity, `claim_limit`, `raise_by`, the calling credential's expiry) and makes no work
  read, so `held`, `blocked` and `available` are read from `/v1/agents/me/next`; each
  agent record carries the limit. The held set comes from the same bounded
  `work` snapshot attention reads across every project granted to the agent. A
  per-agent lock (`Service.claim_gate(agent_id)`, keyed by the agent id) spans the
  current target read, held-set read and write for claims and agent self-assignments.
  The same lock covers the holder read and write for self-release, each task release
  write in `POST /v1/agents/{id}/release-claims`, and assignment writes for the
  expected losing holder (when a coordinator self-assigns a task held by another
  agent, both locks are acquired in sorted normalized key order). Operations for
  unrelated agents can proceed independently.
  The supported setup is one service process. This is
  the service's own gate, so it covers the web page, the client and any other client of
  the route; a `bd update --claim` run by hand on the host, outside this service, is not
  gated by it.
- **Review respond step (slice 2a).** Canonically a requested change stays open until
  the contributor records a `respond` resolution for it, even after a newer revision
  arrives. The task page shows the task's assignee each open request with a "Resolved"
  tick and a short note, plus shared evidence (by default the current revision and
  commit), and records one `respond` through `POST /v1/projects/{id}/tasks/{task}/reviews`
  with `{operation: "respond", contribution, previous, resolutions: [{request, item,
  reason, evidence}]}` (the brief's `requests[].request` and `requests[].id`). After a
  revision is delivered while requests are open, the page leads with this step. Only
  the task's assignee may respond (`403` otherwise; the route checks it and the
  canonical validator enforces it again at the write), and approval waits until no
  request is open. The canonical brief lists at most five open requests; the page
  says how many more there are, and they appear once the first ones are answered.
  A `contribute` through the same route answers `open_items` (the blocking items still
  open after it, `[{request, item, contribution}]`, cut to at most 20) and `open_items_total`
  (all of them, counted before the cut, kittrial-5bb.435). While any is open, it also answers one
  `warnings` sentence per request naming the item ids and the respond record (POST
  `/v1/projects/{id}/tasks/{task}/reviews`, operation respond), never the client command.
  This is advice only, and the revision is recorded (kittrial-5bb.431). The agent
  next-actions sentence names the same ids until each is answered.
  The disposable in-process backend now follows the same rule: a request it records
  carries `needs_respond` and stays open across revisions until a `respond` resolves
  it. Requests recorded in older disposable state, without that flag, keep the old
  rule (the next revision resolves them).
  While the task's latest delivery has a blocking `request-changes` not yet settled by an
  un-invalidated `approve`, a `withdraw`, or full requester item resolution (`resolve-item`), a
  new `contribute` through `POST /v1/projects/{id}/tasks/{task}/reviews` that repeats the same
  commit SHA (case-folded) is refused with HTTP `409` (`error.code: "conflict"`, structured
  `error.detail: {"review_id": "<id>"}`; canonical exception `code:
  "same-commit-changes-requested"`, CLI exit status `2` and endpoint keys `review_status: 409`,
  `review_id`, `review_answered`) on both the endpoint and in-process backends (kittrial-5bb.556).
  While any blocking item is open, `error.message` is `this commit was already reviewed and
  changes were requested; answer the review with respond, or deliver a new commit (review <id>)`;
  once every blocking item is answered with `respond` and awaits re-review, `error.message` is
  `this commit was already reviewed and its requested changes were answered; wait for the
  reviewer to review it again, or deliver a new commit (review <id>)`. An exact `operation_id`
  retry of the original `contribute` (with a new or omitted `Idempotency-Key`) still reconciles
  (`201`, `reconciled: true`) on both backends without duplicating the contribution; a repeat
  with the same `Idempotency-Key` replays the stored first `201` answer (`reconciled: false` on
  the endpoint backend, no `reconciled` key on the in-process backend) without duplicating it.
- **Account lookup residual risk.** `GET /v1/accounts/lookup` answers exact usernames
  for a project administrator. With the in-process backend any account may create a
  project and so become one; with the endpoint backend only a superuser registers projects
  and becomes their first owner. An account holder who is a project administrator can
  therefore still test whether a given username exists.
  Mitigations: exact match only (no prefix or search), the same 404 for missing,
  partial and disabled accounts, at most 20 lookups per principal per 10 minutes
  (`429 rate_limited` beyond that; in memory, reset on restart) and an audit event
  per authorized lookup on that project (`accounts.lookup`, outcome
  `found`/`not_found`/`throttled`, reason `username_hmac=<16 hex>`: HMAC-SHA256 of
  the lower-cased name under a per-deployment key, never the name itself). The key
  (`lookup_audit_key`) is generated once into the private service state and is never
  logged or returned; it is backed up and restored with that state, and deleting it
  only makes earlier digests incomparable with later ones. Operators who need stronger guarantees
  should disable self-service project creation (section 12 of the design) so only
  real project owners can look names up.
- **What an agent is told to do next (`GET /v1/agents/me/next`, and the attention on
  each agent card).** Closed limitation `endpoint-blocked-signal`, and more
  (kittrial-5bb.114): on `--backend endpoint` this read used to take everything from
  the `bd list` snapshot, whose rows carry no review state and no checkpoint, so an
  agent with changes requested, a contribution awaiting review or a blocker was told
  there was nothing to do. The agent's own tasks now come from the canonical `work`
  view. Complete unfiltered snapshots supply own states and claimable suggestions
  from ONE canonical `work --whole` command per project (kittrial-5bb.592 r4), up to
  the 1,000-row bound, without `bd list`. Each `work` command is a new endpoint
  process that re-exports the project and recomputes its whole queue, so the earlier
  walk of 100-row pages cost one process per page (five for a 450-row project, on
  every Agents page, My work and next-step read). On the single-agent route, an
  incomplete snapshot (more than 1,000 rows) falls back to one owner-filtered
  `work --whole` read, so tasks beyond the project snapshot bound are recovered: at
  most two `work` commands in all (250 own tasks after a full unfiltered read cost
  two, where the page walk cost thirteen). The claimable suggestions to fill the
  50-action list (`AGENT_ACTION_LIMIT`) come from the rows that one read carries. Owner-filtered recovery also stops at 1,000 rows;
  its counts are lower bounds when more remain. Owner lists reuse the bounded
  unfiltered snapshot and can under-count own tasks beyond it. In-process projects cost one
  snapshot read. `snapshot_truncated` marks incomplete project suggestions/counts;
  `own_tasks_truncated` marks incomplete own counts; `actions_truncated` marks a
  suggestion or action cap. `truncated` is their combined signal. Counts over an
  incomplete source are lower bounds, not project totals: summaries say "at least N".
  An incomplete read with no observed own work says `unknown`, never `idle`;
  observed claimable actions are still offered. A view that was never computed is
  the separate state `not-computed`, so the two meanings (`unknown` = an incomplete
  read with lower bounds; `not-computed` = no read at all) cannot be confused.
  A failed work read of a still-authorized
  project says `error`, increments `read_errors`, and marks snapshot and own counts
  incomplete. Successful projects retain their actions. Projects the principal can
  no longer read are excluded. Nothing is cached across requests
  by the attention calculation, and live authority is checked before every project.
  - **One action per own task, in this order:** `changes-requested` (priority 1, with
    `requests`, the request-changes record ids, and whose_move/next from the brief
    route; `links.reviews` points at `GET /v1/projects/{id}/tasks/{task}/brief`
    where a web agent reads the item text), `blocked` (2: the latest checkpoint
    lists an open `blocker` or `dependency` on undelivered work; with `open_items`,
    `blocking_items`, `blocked_since` and `newer_activity`),
    `in-progress` (3: claimed, not closed, nothing delivered yet, with `newer_activity`), then
    review work and `claimable-task` (4, see below), then `awaiting-review` and `awaiting-integration` (5).
    `review-error` (priority 2) names the malformed state and asks an operator to reconcile it;
    other own states get `review-state`, naming the state and who acts next. Neither
    silently disappears from the action list. Action **kind names** are the client
    contract. Numeric priorities are relative sorting hints, can change between kit
    revisions, and must not be treated as a stable enum. With both undelivered work
    and a delivered contribution, the state is `working`, while the waiting action
    remains visible after work the agent can do.
    Questions, decisions and corrections do not block. If an answer is needed to
    proceed, record a blocker rather than only a question. Delivered tasks follow
    their review state regardless of checkpoint items.
    On an older endpoint that omits `blocking_items`, attention and My work use
    its validated `open_items` count to preserve that endpoint's blocking policy.
    An explicit unreadable or malformed blocking count stays unknown.
    The action's 20-request-id cap is defensive projection of injected oversized
    rows. Real writes refuse a second request-changes record on the same
    contribution; this cap is not a verified reachable review sequence.
    Explicitly unreadable checkpoint history keeps both item counts `null` and gets
    `checkpoint-error`, asking an operator to reconcile it. Unknown does not count
    as zero unresolved items or as undelivered work the agent can safely continue.
    Native unreadable cases include conflicting valid checkpoint roots or links,
    cycles and missing predecessor records. A malformed ignored checkpoint comment
    alone does not trigger this error: the last valid checkpoint still stands.
    An invalid imported in-process checkpoint pointer can also produce unknown
    history; it is a separate backend case. Delivered work keeps its review action.
  - **Review work (kittrial-5bb.115).** Two kinds, for an agent that holds the reviews
    capability in the project. They come from the same `work` snapshot: no further
    read.
    - `to-review`: a contribution that awaits review and that this agent has not
      recommended yet. The agent reviews it and records a recommendation or requests
      changes. `who` is `agent`.
    - `review-recommended`: a contribution that awaits review and has a standing
      recommendation, shown to an agent **whose owner can approve**. An agent cannot
      approve: the action says to tell the owner it is ready. `who` is `owner`.
    - An agent is shown a delivery only if it could itself recommend it: not its own
      task or contribution, not its owner's, not another agent of its owner's, and
      only in a project it is granted.
    - Each action carries `recommended_by`, `contribution` and `commit`.
    - `counts` gains `review_recommended` and `to_review`. At most 20 review actions in
      all, over every project the agent is granted (recommended ones first), are
      listed, so claimable work stays on the list. The counts are exact and
      `truncated` says when more exist.
    - **The `state` values do not change for review work.** An agent with nothing of
      its own and something to review still reads `idle`. The `summary` names the
      review work whenever a count is not zero ("1 contribution(s) recommended for
      approval: tell the owner; 2 contribution(s) to review."), so an owner looking at
      the agent list is not told there is nothing to do.
    - The prompt copied from My work (`GET /v1/me/work`, `agent_prompts`) names the
      same work. A person who may review but not approve gets "Contributions you could
      review" with the contributions of other people that nobody of theirs has
      recommended yet; an approver's review lines add "recommended by N reviewer(s)".
    - **On a mixed installation** (this service over an endpoint that does not yet put
      `contribution_author` on a work row, in a staged upgrade or a rollback) no
      recommendation is counted on such a row: there is no `review-recommended`
      action, the queue row and My work show none, and every delivery that awaits
      review reads as not yet recommended, until the endpoint is updated. The service
      does not guess who delivered from the task's assignee. The task's brief still
      shows an independent recommendation. A delivery whose task was reassigned or
      unassigned afterwards is offered as `to-review` to the agent that delivered it;
      its recommendation is refused with 403 and nothing is written. A reviewer that
      has already recommended a delivery is not offered it again: the names that are
      not counted are on the row as `recommended_unchecked` and are used for that one
      question only. Update the endpoint and the service together and none of this is
      seen (docs/REVIEWS.md, "A mixed installation").
    - **"Already recommended?" is asked by person** (kittrial-5bb.154), of an agent's
      actions and of My work alike: an agent is not offered a delivery that it, its
      owner or another agent of its owner has recommended, and My work does not list
      it under "Contributions you could review". (An agent used to be asked whether
      THIS AGENT had recommended it, so a person's second agent was offered it.)
      Another person's agent is still offered it. A second recommendation by the same
      person is refused with 409 and the sentence in docs/REVIEWS.md, which names the
      ways on: request changes, or wait for a revision or a decision.
    - The prompt's "delivered by" names the contribution's author when the row gives
      it, not the task's assignee, so a reassignment does not rename who delivered.
      When the row does not give it (a mixed installation, above) the prompt reads
      "delivered by: not stated by this server (the task is assigned to NAME)": the
      assignee is named as the assignee, and nobody as the one who delivered.
    - After a reassignment the new assignee's agent lists the task as
      `awaiting-review` ("Waiting for a human review decision."). That is meant: the
      task is that agent's now, whoever delivered the contribution on it, and there is
      nothing for it to do until the review is decided.
  - **Order within a priority is part of the contract; the numbers are not.**
    `review-recommended`, `to-review` and `claimable-task` all carry priority 4 and
    are listed in that order. Within `in-progress`, actions with `newer_activity: true`
    come first, before the 50-action cap; other ties are by project and then task.
    `counts.newer_activity` counts observed owned undelivered tasks with confirmed
    newer activity, including blocked tasks, even when not all actions are listed.
    The summary names that count; with incomplete own reads it says "at least N".
    A task without a checkpoint has an unknown (`null`) flag, not confirmed silence.
    The linked `/brief` preserves bounded newer counts, references, omissions and
    coverage; its `newer.history` is the authorized task `/history` route. SSH-only
    `history_new` and `verify` commands are omitted. Read history to reconcile unknown
    coverage; reading acknowledges nothing.
    - **A stable newer-activity marker (kittrial-5bb.351).** A held action (`blocked`
      or `in-progress`) and every row of `GET /v1/agents/me/wait` carry
      `newer_activity_marker` beside `newer_activity`, `newer_activity_by_others`,
      `newer_activity_own`, `newer_activity_coverage` and `unresolved_directions`.
      The marker is the newest other-party entry the agent's checkpoint did not
      incorporate, written `<entry_id>:<16 hex>`, or `fields:<16 hex>` when there is
      none; the hex covers that entry's current content and the current title,
      description and acceptance (kittrial-5bb.354). It changes for each new
      other-party entry, when that newest entry is **edited**, and when one of those
      three fields is edited; never for a claim or a status change, and it never
      encodes a timestamp. The agent's own entries do not move it. It is `null` only
      without a valid checkpoint (or for a legacy checkpoint with no timestamp at all).
      A legacy checkpoint with the switch off is read by the released timestamp rule and
      gets the same marker, with `newer_activity_coverage: timestamp` saying that a
      backdated arrival or an older edit can be missed; a client then falls back to
      `newer_activity`, which keeps its released rule. The wait fingerprint includes the
      marker, so a second coordinator
      comment, an edit to the newest one, or a description edit wakes a waiting bridge
      even while the boolean stays `true`. Alongside it, `newer_activity_fields` carries
      the current title/description/acceptance digest alone as 16 hex characters
      (kittrial-5bb.367 F2b): it moves only when one of those three fields is edited,
      never for a claim, status change or the owner's own comment, and is `null` without
      a valid checkpoint. A bridge can therefore tell a field edit from the agent's own
      checkpoint (the marker moves in both cases, this digest only in the first).
      `wait_newer_activity_marker` is the checkpoint-independent marker a worker's
      `wait` fingerprints (kittrial-5bb.369): the newest entry by anybody other than the
      assignee across the whole task, folded with the same fields digest, or
      `fields:<16 hex>` when nobody else has written. It is computed even before the
      first checkpoint, so the agent's own plan checkpoint does not wake its own wait;
      a new or edited other-party entry, another actor's checkpoint and a field edit
      still do. The worker fingerprint compares it instead of `checkpoint_at`,
      `open_items`, `blocking_items`, `newer_activity` and `newer_activity_marker`, and
      keeps `review_state`, `whose_move`, `next_actor`, the assignment (`owner`),
      `status` (claim/release), `pending_review_items`, `contribution_id` and
      `redelivered`; the coordinator form and its fingerprint are unchanged. A held
      action, a wait row and the task read's `activity` block all carry the field, from
      the one computation. All eight fields are defined once in
      docs/BRIEFINGS.md, "Newer activity: one definition".
    - **The task read carries the same fields and the changes (kittrial-5bb.354).**
      `GET /v1/projects/{pid}/tasks/{tid}/brief` adds `activity` (the same seven fields,
      from the same computation as next and wait) and `changes_since_checkpoint`: the
      entries since the checkpoint, newest first, with author, time, own or other, new,
      edited or late, and a clipped body, plus the changed title, description or
      acceptance with its current and previous value and "who made the change is not
      recorded". The section and its bounds are in docs/BRIEFINGS.md, "Changes since
      your checkpoint". The task page shows it under "Where it stands". An endpoint
      older than this kit omits both blocks: they read `null`.
    No kind was renumbered when these two were added. A
    client relies on the order of `next_actions` and on the kind names.
  - **Why the two waiting kinds are last.** An agent, and anything that wakes it,
    takes the first action. The agent can do nothing about a contribution that waits
    for a reviewer or for integration, so those never sit ahead of work it can do.
    They are still listed and counted.
    A redelivery with `supersedes` does not clear requested changes: submit a
    structured response answering each outstanding item against the current
    contribution. The canonical review state changes only when those items are
    answered (or the reviewer records their disposition).
  - **A blocked task can stay quiet.** `blocked_since` is when the latest checkpoint
    was written; its own subsequent authored records do not make `newer_activity`
    true. Another native actor's comment does, comparing with the current assignee
    even when the checkpoint author held the task before reassignment. On the
    in-process backend attributed owner edits also count. Unattributed native title
    and description edits stay quiet; people comment to wake the agent. No editor
    is inferred from the original creator. The brief's separate checkpoint freshness flag still compares
    the full snapshot for checkpoint reconciliation. An agent can leave a quiet task
    alone instead of
    re-reading it and writing another checkpoint on every wake.
  - **`counts`** are over the agent's own tasks: `claimed` (every task it holds that
    the `work` view lists: open ones, and closed ones whose review is still active),
    `changes_requested`, `blocked`, `in_progress` (not delivered and not blocked),
    `awaiting_review`, `awaiting_integration`, `review_errors`, `checkpoint_errors`,
    and `claimable` for the project. `read_errors` counts failed authorized-project
    work reads. Delivered work does not count as blocked.
    `open_items` still counts all open kinds; `blocking_items` counts the two
    blocking kinds. Unknown counts are preserved rather than treated as zero.
  - **`state`**: a failed authorized work read takes `error`; otherwise
    `changes-requested`, `error`, `blocked`, `working`, `waiting-review`,
    `waiting-integration`, `unknown` (incomplete with no observed own work), or
    `idle`, the first that applies.
    An error-only queue names its review/checkpoint error and operator action.
  - `GET /v1/me/work` (a person's own queue) uses the same kind and delivered-state
    policy, with its bounded per-task detail reads described above.
- Administrative audit coverage is partial: login outcomes, authorization
  denials and every successful idempotent mutation are recorded; a per-field
  before/after administrative trail is not implemented.
- The state store is a single JSON document guarded by one in-process lock, written
  with a unique temporary and an atomic replace. Run exactly one service process;
  multi-process or multi-host scale-out is out of scope and would need a
  transactional store. The store lock is also the authority/revocation boundary: a
  revocation cannot interleave between an authority check and the mutation it
  authorizes.
- The final-owner invariant is enforced for every caller, including a superuser.
  Recovery is explicit and accepted: assign `owner` to another member first, then
  demote, remove or disable the previous sole owner. Review approval is owner-only;
  a contributor cannot approve, and a worker credential never can.

## Contributor comments, assignment and checkpoint forms

The task page offers a literal comment and the existing canonical checkpoint form
to writers. Comments use `POST /v1/projects/{project}/tasks/{task}/comments` with
exactly `{"text":"..."}`, under `tasks.write`. The authenticated principal supplies
the native author. Text is limited to 65536 UTF-8 bytes; NUL and reserved structured
record envelopes (including their future-version/BOM/CRLF spellings) are refused.
The service transports literal text as an attachment. Audit records contain the task
and byte count, rather than duplicating comment contents.

Assignment uses its own canonical `task-assign` action and `coordinate` capability.
A contributor's generic task update remains on `tasks.write`; the assignment form
and `POST /v1/projects/{project}/tasks/{task}/assign` require coordinate authority.
`GET /v1/projects/{project}/assignment-roster` pages existing eligible identities in
that project with `limit` and an opaque `next_cursor`. It exposes actor, name and
kind, without credentials or new access grants. Eligibility is checked again under
the canonical project and live-authority locks when assignment takes effect.

A host CLI or bound SSH assignment uses the installation's roster. Set
`http_state` in `deployment.private.json` to the same absolute path the HTTP
service uses. With no setting, the resolver looks for `http-state.json` in the
runtime root. Keep the state file private to the service account with mode 0600.
The endpoint reads as its OS account. A bound SSH endpoint that runs under
another OS account receives the roster refusal for that private file.
The wrapper refuses an unreadable deployment configuration at launch. On the
running endpoint, an unreadable configured roster is reported in the assignment
reply. With no configured or default state, known native identities remain
assignable. HTTP IDs and unresolved targets require a readable live roster.
The raw assignment path uses one complete tracker export for the history lookup
when an assignee is explicitly named. Omitting the assignee or clearing it skips
the roster and export.

An assignment body carries exactly `expected_assignee`, `assignee`, `reason`,
`allow_pending_review` and `allow_held_slot`. Unassigned means JSON `null`, not an
empty or guessed identity. The incoming `assignee` may also be a display name of
at most 120 printable characters. An exact actor ID takes precedence. The reserved
HTTP ID shape is only eligible for an exact ID lookup. A display
name must be unique among project identities, including identities currently
ineligible for assignment. Actors recorded in project history keep their exact
IDs. The assignment and its notice use the resolved actor ID. An agent assigning
itself through the HTTP route uses its exact ID, which invokes the claim capacity
check. Both flags are explicit booleans. The reason is literal
plain text, up to 1000 characters. The request requires an `Idempotency-Key`; reuse
the same key and body after an uncertain result. The current assignee must match
the expected one. Stale holders, disabled or removed identities, foreign project
targets, unreadable state and missing authority refuse without an assignment effect.

Assignment changes the assignee. Unassigning an `in_progress` task with no
contribution in flight also returns its native status to `open`. An undelivered
ordinary task then appears in the available-work queue and another contributor
can claim it. Unassigning a `blocked` task leaves it blocked: it has no holder and
is not claimable (kittrial-5bb.291 item 4), so it stays out of the available-work
queue until somebody reopens it. A task with delivered history retains the existing delivered-work
claim guard; use assignment to name its next holder. With an in-flight contribution,
unassignment retains its status and review items, and an awaiting-review or
changes-requested contribution still requires the explicit displacement flag.
Other assignments retain status: a closed task can be reassigned and stays closed;
an epic may be assigned, but that does not make it claimable as an ordinary task.
Assignment never claims the task, releases a merge slot, completes review items
or changes approval party rules.
Changing a holder with an open contribution awaiting review or changes requested
requires `allow_pending_review=true`. Changing the holder who holds the merge slot
for this task separately requires `allow_held_slot=true`. Pending review items and
the slot remain in their existing state when either override is used. A coordinator
cannot approve their own party's work by assigning it to their own agent where
`approval_by_another_party` is on.

The same guarded operation appends a reserved `Kind: task-assignment-v1` native
comment recording who assigned, from whom, to whom, server UTC time and the reason.
Both holders see durable polling notices in the brief, `work --mine` and the lane
board. Closed-task notices appear beside the work queue and do not add actionable
tasks; the previous holder sees “This task was taken from you by NAME: reason” and
the new holder sees “Assigned to you by NAME: reason”. Bounded reads report older
omissions; complete native history remains available. Reading is not acknowledgement,
and no push delivery is claimed. Older kits treat the new kind as an ordinary comment. A restore under a different
project name preserves its original native text and project binding; it does not
rebind old assignment notices to the restored project.

The native update and comment are two tracker calls inside one guarded operation,
not a database transaction across both calls. If the update may have committed but
the notice or response fails, the operation remains uncertain. An exact retry never
repeats the update or restores an old holder. Inspect the canonical row, history and
operation journal before attempting a fresh assignment intent. A committed replay
returns its original result without changing a later assignee, and still requires
current caller authority. When the assignment was to the caller itself or to a sub-label
of it, the original result goes out only while that name still holds the task; otherwise
the answer is the 409 of a repeated claim (kittrial-eu96). A stored result that does not
say who got the task is never sent out: 409 with a sentence that says so.

The Python client has `assignment_roster(project, limit, cursor)` and
`assign_task(project, task, expected_assignee, assignee, reason, ...)`. Its named
commands are `assignment-roster PROJECT` and `assign-task PROJECT TASK` with an
explicit `--expected-assignee NAME` or `--expected-unassigned`, an explicit
`--assignee NAME` or `--unassign`, `--reason`, and optional separately named override
flags. Keep an explicit `--idempotency-key` to reconcile an uncertain operation.
The browser freezes an uncertain assignment's payload and key for an identical retry;
a stale-holder refusal retains the user's reason and asks them to reload the task.

### Agent scores: the roster, the brief and the web (kittrial-5bb.650.4)

Agent scores are read-time aggregates of one project's canonical review records, per
lane (actor), per model and per (lane, model), over a window of `days`. They are served
by `GET /v1/projects/{project}/scores` and, across the signed-in person's projects, by
`GET /v1/scores`. The web project tab **Scores** (`/p/{project}/scores`, beside
**Lanes**) draws the project read as three tables with a `7d`/`30d`/`90d`/`all` window
and a coverage banner; its filter narrows the rows it already holds. The read is scoped
for its own viewer by the lanes rule (an installation operator, a project owner or
coordinator, or an agent with a live coordinator grant reads every lane; anyone else
reads their own agents' lanes only), and the answer's `scope` and `scope_basis` say
which. An unassessed contribution is counted as unassessed, never as a held claim.

**Assignment roster.** `GET /v1/projects/{project}/assignment-roster` is unchanged by
default. With `?include_scores=true` (`false` or `0` is the default; any other value is
refused 422) the page also carries `scores_window_days` (30) and, on every candidate, a
compact `score_summary`: `model`, `rounds_avg`, `tasks_approved`, `honest_claims`
(`18/19` held out of the assessed claims, or `unassessed`), `blocking_per_round`,
`median_reply_s` (seconds, or null) and `recent_stalls`; a candidate with no scored lane
in the window carries `null`. The scores cost one scores read of the project, scoped for
the caller: read under the scope in force before the read, and cut under the one in force
after it, never wider, with the caller's standing for the roster asked again before the
page is fixed. If the scores read fails or runs out of its work budget, the roster still
answers `200` with `score_summary: null` on every candidate and `scores_unavailable` set
(`budget_exceeded` or `read_failed`), so task assignment never breaks when only the score
decoration is unavailable. A cursor belongs to its whole query: one
minted with `include_scores=true` is stale (409) without it, and the reverse. The Python
client is `assignment_roster(project, limit, cursor, include_scores=False)` and the
command is `assignment-roster PROJECT --with-scores`. The assignment form asks for the
scores with the roster and shows the summary under the chosen candidate, or that the
candidate has no scored activity; the form computes no number of its own.

**Brief.** The task brief (`GET /v1/projects/{project}/tasks/{task}/brief`, `brief
TASK`) may carry two optional blocks, `assignee_score` and `reviewer_score`, in the
`score_summary` shape. The reviewer is the reviewer named by an open review request,
else the author of the newest open change request. A block is attached only when all
three hold:

1. the caller may see that lane's scores: every lane for `scope` `all`; for `own`, the
   caller's own lane and their own agents' lanes. Over HTTP this is decided as the
   scores route decides its own answer: under the lock, after the snapshot was read, in
   the scope in force then, never wider than the one in force when the snapshot was read;
2. a warm snapshot of the project's scores is already present. A warm snapshot is one a
   scores read left behind that is still exactly what a scores read would answer now: a
   report for the project's current tracker generation, judged under the same authority
   state (the agent registry, its credentials and coordinator grants, and the project's
   stalled-lane nudges), and computed within the scores cache's time bucket (60 seconds).
   It is the project's cache file on a server that runs the endpoint, and the service's
   own memory on a server that folds in process. A brief never computes one: with none
   such, a caller who may see the assignee reads `score_state: "cold"` and
   `assignee_score: null` instead, and nothing is exported or folded. The snapshot is
   read at most once per brief, and only for a caller who may see some lane; a project
   with no snapshot costs the brief one failed open, and one whose snapshot went stale
   with time alone costs one small file read;
3. the score keys are measured against the 6000-byte threshold on the actual serialized
   UTF-8 bytes returned on the wire (`indent=2` plus trailing newline for CLI JSON,
   rendered text for CLI text, and the complete wire JSON envelope including `generated_at`
   and the trailing newline for the HTTP brief). The score keys are the first thing dropped
   when adding one would reach 6000 bytes, in the order: the reviewer's block, then the
   assignee's, then `score_state`. The brief envelope as a whole is NOT bounded at 6000
   bytes: once all score fields are dropped, a score-free envelope can still exceed 6000
   bytes (measured worst case 6618 bytes in the wire fixture; an overall envelope ceiling
   is tracked as follow-up `kittrial-5bb.725`).

With a warm snapshot the brief says `score_state: "warm"`; a warm snapshot with no row for
the lane says the same and carries `assignee_score: null` (the lane has no scored activity
in the window). A caller who may see neither lane reads a brief with none of these keys.
The rendered brief shows each block as one line (`Assignee score: model=... |
rounds_avg=... | approved=... | honest=... | blocking/round=... | median_reply=... |
stalls=...`); a cold brief simply has no score line. `brief TASK --no-scores` reads none
of these keys and asks for no snapshot; the HTTP service reads the briefs it serves with
that flag, so that the block is attached exactly once, by the service, under its own
caller's live lanes scope.

**Agents tab.** After the agents are drawn, the page makes one lazy
`GET /v1/scores?days=30&limit=50` and fills a one-line score badge under each of the
signed-in person's agents that has a lane in it; an agent with no lane stays unscored,
and a refused or failed read leaves every badge hidden. The agents read itself is as
fast as before, and a filter change redraws the badges from the answer already in hand.

The checkpoint form carries every existing open item, its source, the current
previous checkpoint and activity cursor from the canonical template. Resolving an
item requires an explicit reason and evidence. Missing, incomplete or stale context
blocks a changed save; an identical previously recorded checkpoint may reconcile
without writing again. A refresh failure retains the user's inputs. Neither comments nor
assignment notices infer checkpoint acknowledgements, activity digests or lifecycle
facts.

### Voided assessments: validity fixed when the void is made (kittrial-5bb.669)

An assessment (`Kind: score-assessment-v1`) is retired by a void record (`Kind:
score-assessment-void-v1`), written with `POST /v1/projects/{project}/tasks/{task}/score-assessments`
and `operation: void-claim-check`: by the assessor's own hand, or by standing (a signed-in
owner, coordinator or superuser of the project, or an agent whose coordinator grant there is
in effect through the credential it sends). A void by standing is written only while that
standing holds, and the kit stores the evidence of that moment on the record (`authority`:
the kind of grant, `role` or `agent-grant`; the holder; the credential an agent's standing was
judged through; the project; and the time). From then on the void's validity is fixed: the
fold reads that evidence and never asks the live authority again, so a grant taken back, a
role lowered, an account disabled, or a key that lapses, expires or is rotated moves no score,
and a new key or grant restores nothing. The next void needs a live standing again and is
refused (403) without one; an exact retry of a written void reconciles to the record it made.
A void written by an older kit, with no evidence on it, is still judged against its author's
live standing, as before. A worker credential of an owner's has no standing, whatever actor
name it sends.

**Compromise is the one exception.** `POST /v1/agents/{agent}/credentials/{credential}/revoke`
takes an optional `compromised_at` (text: an ISO-8601 moment that is not in the future; a
credential already revoked can still take the statement, and a second, different time is a
conflict, 409). The credential views show `compromised_at`, and a credential that carries one
is never pruned. A void whose evidence stands through that credential (whether by coordinator
grant or as the assessor's own void) and was made strictly after the stated time is listed in
the scores report (`listed_voids`: the void record, the assessment, the task, the credential,
the agent, both times and `reversed`) and still counts: a compromise alone moves no score. Such
a void is reversed only by an explicit, recorded operator un-void of the void record
(`admin.py void-record PROJECT --actor OPERATOR --file PAYLOAD`, a `void-record` payload whose
target is the void record's own comment id with `target_kind: score-assessment-void`), which
the fold honours on a host whose operators (`ORCHESTRA_OPERATORS`, or the deployment's operator
list) name its author; `reversed` then reads `true` and the assessment stands again. Under
`scope: own` a caller's listing shows only the voids their own lanes made. Legacy evidence-free
voids written before this model (Slice 2 / kittrial-5bb.669) continue to fold against live
coordinator standing for backward compatibility. New voids carry write-time authority evidence when
they are written with an agent credential (agent-grant when the agent holds a coordinator grant in
the project, else agent-self for its own void), by coordinator role or grant standing, or by a
host operator's standing (operator). A person's own void, a worker credential's own void and a
host operator's own void store none. Because void
authority evidence is self-certifying at read time, the reserved
comment-prefix gate on raw comment writes is the trust boundary that prevents unverified
callers from planting forged evidence.

## 11. Unresolved office decisions (owner, before rollout)

1. Hostname, certificate operator and renewal process.
2. Reverse-proxy trust boundary and whether the proxy terminates TLS or the
   service does.
3. Secret-store location and backup-key owner.
4. Retention period and recovery objectives for audit, state and backups.
5. Whether to bind an external identity provider (SSO) or MFA, and when.
6. Network exposure and any approved browser origin list.
7. The personal-agent design decisions (checkpoint item `owner-decisions-pending`)
   were settled by the owner on 2026-09-27 (comment
   `01a0e2f2-569c-7d03-94ee-36b8dd61940a`): decisions 1, 2, 3, 5, 6, 7 and 8 keep
   the coordinator proposal as implemented; decision 4 (project owners/admins list
   and revoke agents in their project) and decision 9 (recommend VS Code secret
   storage or the OS credential store first, environment variable only as a
   documented fallback, never a literal `export` of the secret) are implemented in
   this revision. On 2026-09-29 the owner updated decision 9 in practice: the secret
   lives in a per-agent curl config file in the user profile, used with `curl -K`
   (section 6, "Personal agents"); the rest of decision 9 stands. The `owner-decisions-pending` checkpoint item is therefore
   resolved; the disposable-build caveat below still stands until rollout decisions
   1-6 in this list are recorded.

Until these are recorded, this service is a disposable local validation build,
not an office deployment.


### Assignment notices across rollback and restore

The released older kit reads an assignment notice as an ordinary comment and can
accept a lookalike record through its raw comment path. On re-upgrade, notices are
shown only along a holder-change chain anchored in the task's current native
assignee; a notice that disagrees with that row is ignored. A notice never becomes
a second source of ownership. `restore-new` retains the native comments and current
assignee but does not rebind their original project: previous holders lose the
assignment notices in their work and lane views of the new project, while the
original comments remain in task history. The assignment-roster read uses shared
project and authority locks so concurrent readers do not queue behind an exclusive
read lock; assignment effects retain their exclusive guards.

### Named requirements baseline readers

Baseline cuts require compatible readers on every installation that may restore
the project. The member routes and owner cut use the canonical endpoint; their
new sidecar files are included in the explicit backup allowlist. A cut freezes
pending wording without accepting it. See REQUIREMENTS.md for fixed routes,
names, limits and same-account saved retry behavior, and OPERATIONS.md for
interrupted-cut/restore handling and the forward-only older-reader boundary.
Install compatible readers before creating new baseline-family files; retain a
verified backup from before the first new-family write for any older-kit rollback.
This does not choose office settings or a deployment schedule.

## Session idle and absolute limits

An installation sets how long a browser session may sit unused before it signs out, and
how long it may live at all. The web service takes two flags, and the private office JSON
takes the two settings `office_service.py` forwards as those flags:

| Limit | Flag | Private office JSON | Bounds | Default |
| --- | --- | --- | --- | --- |
| idle window | `--session-idle-minutes MINUTES` | `"session_idle_minutes": N` | 5 to 1440 whole minutes (5 minutes to 24 hours) | 30 |
| absolute limit | `--session-absolute-hours HOURS` | `"session_absolute_hours": N` | 1 to 168 whole hours (1 hour to 7 days) | 12 |
| interview public origin | `--public-origin ORIGIN` | `"public_origin": "https://host[:port]"` | HTTPS origin only, no path/query/fragment (required with HTTPS before interview links can bind) | unset |
| interview guest idle window | `--interview-session-idle-minutes MINUTES` | `"interview_session_idle_minutes": N` | 60 to 4320 whole minutes (1 to 72 hours) | 1440 |
| interview guest absolute limit | `--interview-session-absolute-hours HOURS` | `"interview_session_absolute_hours": N` | 24 to 336 whole hours (1 to 14 days; `>=` idle) | 168 |

The absolute limit must not be shorter than the idle window. A value outside its bounds, a
value that is not a whole number, and an absolute limit shorter than the idle window are
refused at startup: one sentence naming the bounds and what was given, a non-zero exit
before the state document is opened, and nothing written or clamped. An installation that
sets neither keeps 30 minutes and 12 hours exactly as they were before this setting
existed.

To change them, edit the private office JSON named by `--config` (or, where the web service
is run by a unit of its own, the two flags in its `ExecStart`) and restart the service. A
session that is already signed in keeps the deadlines it was issued with. The next
sign-in carries the new ones. A successful authentication can refresh the idle
deadline at the 60-second activity cadence, up to the absolute limit.

`GET /v1/sessions/current` answers a browser session with the window and its own deadlines:
`idle_seconds`, `absolute_seconds`, `idle_expires_at` (the usable durable idle deadline)
and `absolute_expires_at` (which no use extends). During healthy use the idle deadline
can be up to 60 seconds earlier than one computed from the latest request. A worker or
agent credential has no browser session and the answer carries none of those fields, exactly
as before.

The page keeps a long task alive with `web/js/api.js`: `keepAlive()` is one authenticated
session read, and `keepAliveWhileVisible({intervalMs, warnMs})` repeats it only while
`document.visibilityState === 'visible'` (a hidden tab makes no request), stops on a
sign-out and on an expired session's `401`, and dispatches `orchestra:session-idle-warning`
(a `CustomEvent` on the document, with `idleSeconds`, `idleExpiresAt` and `remainingSeconds`)
shortly before the idle deadline it last heard about. The browser touches once per
half idle window, at least 150 seconds apart, so a healthy touch can persist its stamp
before the usable deadline. The agent set-up wizard uses this check (kittrial-5bb.329).

## Password rule

The installation's password minimum is a setting, `--password-min-length N` on the web
service and `"password_min_length": N` in the private office JSON, a whole number from 1
to 1024, default **5** (kittrial-5bb.547; it was 1 in kittrial-5bb.363 and 12 in kittrial-5bb.501). An installation that sets another value, 1
included, keeps it. A value outside the bounds, or
one that is not a whole number, is refused at startup with one sentence and a non-zero
exit before the state document is opened; nothing is clamped. The **1024 maximum stays**,
documented as a bound on the work one request may ask for, not as a policy about what a
password should look like.

Every place a password is set asks for it twice and refuses a mismatch before anything is
sent or stored. On the web that is the account page's "Change password" and the reset
page's "Set a new password" (the administrator's reset only issues the single-use code;
the new password is chosen on that reset page). The host bootstrap prompt
(`http_service.py --bootstrap-user`, which `orc.sh user` calls) asks twice too, and a
mismatch creates no account; the confirmation lives in that prompt, not in the shell
wrapper.
The account page states the server's rule from `GET /v1/sessions/current`:
`user.password_min_length` (the same value is in the sign-in answer), so no hard-coded
minimum remains in the browser code. The reset page is signed out, so there is no session
answer to read: it states no number and shows the server's own 422 sentence, which names
the configured range, when the password is sent. The host bootstrap prompt names the range
(`New superuser password (5 to 1024 characters)`). The log-in limits are those of
`docs/HTTP_TRANSPORT_DESIGN.md` section 4: a pair count, a per-account and a per-source count
with slow mode, and a password change shares them.

The reset page asks for the account's login name; an account ID from an older reset instruction
still works. `POST /v1/accounts/reset/redeem` carries `identifier`, `reset_value` and
`new_password` in its body. After password-shape validation, the token is looked up before any
identifier match; the identifier must be that token account's exact ID or a login name that the
sign-in username mapping resolves to that account.
The legacy `POST /v1/accounts/{id}/reset/redeem` route remains exact-ID-only. An unknown login,
wrong or expired code, account mismatch and disabled account all have the same 401 answer. Wrong
codes count toward the sign-in slowdown for that login name and source; using the account ID does
not provide a separate budget. If one account's login name is another account's ID, both resolved
accounts are throttled before the token is examined, and a failure feeds both accounts' counts;
the token match never selects a throttle bucket. Failed-redemption audits contain neither the
identifier nor the code and each 401 refusal writes one audit entry, successes name only the
resolved account ID, and repeated 429 responses use the invite routes' audit-flood suppression.
A password change, reset redemption or account disable always revokes every session and
worker credential for the account. The effective agent credential policy controls only
agent credentials: Office always revokes them; a validated Home policy whose
`revoke_agent_credentials_on_account_change` is exactly `false` keeps them. An unreadable
or malformed policy fails closed to revocation. A kept credential cannot authenticate or
refresh while its owner is disabled; any future account re-enable must revoke those
credentials or explicitly ask about them. No account re-enable route is added.

A superuser issuing a reset under Home may choose revocation instead of the default keep;
Office and any effective policy requiring revocation refuse a keep request. The resolved
choice is frozen on the reset record. Redemption accepts no keep/revoke input: a frozen
revoke stays revoked, and a frozen keep becomes revoke if the current policy tightens or
cannot be read. A legacy token without the field, or a malformed value, revokes. Issuing
the token itself changes no credentials.

Dedicated preview routes are available at `POST /v1/accounts/reset/redeem/preview`,
`POST /v1/accounts/{id}/reset/redeem/preview`, `POST /v1/accounts/{id}/password/preview`
and `POST /v1/accounts/{id}/disable/preview`. Their request bodies are the corresponding
final fields without a `preview` field. A released server that does not know these routes
refuses them instead of performing the final mutation. The older routes retain their
optional JSON boolean `preview` for compatibility, but the browser and Python client use
only the dedicated routes. A valid preview performs the same password, live-token,
account-binding, enabled and expiry checks and returns each currently unrevoked agent
credential's ID, agent ID/name and intended `keep`/`revoke` disposition without consuming
the token or changing the account. Authenticated previews run after the final operation's
authority, password and ownership guards. Previews reveal nothing for an invalid or
mismatched reset token and never let the requester choose a disposition. The browser shows
this impact and requires a separate explicit confirmation before the final mutation. If
that final request is throttled after confirmation, resubmitting unchanged inputs retries
the final request rather than consuming another preview attempt. Any input edit expires
that confirmation, and a form never starts a second submission while one is in flight.

Compatibility: the final password-change, reset-issue and account-disable routes now
refuse unknown top-level JSON body fields with 422 `invalid_payload` instead of ignoring
them. Released browser and Python clients send only the documented fields; third-party
integrations must remove any extra fields before upgrading.

Reset-issue audit entries record the frozen policy choice and projected credential/agent
IDs under `projected_*` keys, plus whether issuing withdrew a previous reset. Final
password-change, redemption and disable audit entries record the recomputed revoked and
kept credential IDs and policy choice, including `committed-unsaved` rather than durable
success when the whole-state save fails before atomic replacement. Their `agent_ids` come
only from the classified credential rows; account disable separately records every owned
agent under `owner_agent_ids`. Audit metadata is complete before the event is appended.

The server remains the authority: `http_auth.py` refuses an empty password and one longer
than 1024 characters, refuses one shorter than the configured minimum with a sentence
naming the configured range, and refuses a password made only of whitespace with one
sentence (`A password cannot be only spaces.`) on every surface that sets one: the account
page, the reset page and the host bootstrap. Spaces inside a password are still allowed;
this is not a character-set rule. Changing the setting does not rewrite existing verifiers,
and an older password that is still valid keeps working; the rule applies when a password
is next set.

## Agent credential lifetime

Choose the installation profile at launch with `http_service.py --agent-credential-profile home`
or with `"agent_credential_profile": "home"` in the Office supervisor’s configuration. Use
`office` for the Office-compatible policy. With no selection the service uses Office defaults.
An installation superuser can select and save a profile in **People & access**.

| Setting | Home | Office |
| --- | --- | --- |
| `agent_credential_days` | 365 | 30, subject to an explicit legacy launch lifetime |
| `agent_credential_warning_days` | 14 | 7 |
| `agent_credential_urgent_days` | 3 | 0, off |
| `agent_credential_extend_all` | on | off |
| `revoke_agent_credentials_on_account_change` | off | on |

The saved versioned policy takes precedence. Before the first save, an explicit
`--agent-credential-days DAYS` or Office `"agent_credential_days"` takes precedence over
the selected profile’s lifetime. An explicit `30` is an override. A shorter legacy
lifetime also caps its warning band. After a save, later differing launch options generate
a startup warning. Use **People & access** or the policy PATCH to change the saved values.

`GET /v1/admin/agent-credential-policy` returns the effective `policy`, including its
profile and source. `PATCH` accepts a profile or any of the five settings with a printable
`reason` of up to 200 characters. Only a current enabled installation superuser’s session
can read or change the policy. Changing profile applies the selected defaults before any
explicit settings in the same PATCH. The lifetime is a whole number from 1 through 366.
Warnings are zero to disable or whole days up to the lifetime. An enabled urgent band
must be below the warning band. The two switches require JSON booleans. Office always
revokes agent credentials on account change: PATCH refuses `profile=office` together with
`revoke_agent_credentials_on_account_change=false` with `Office always revokes agent
credentials on account change (decision kittrial-2cic)`. A stored Office record written
before this rule with that switch false is not honoured; GET reports its effective value
as true. The service saves each accepted change and its actor, reason and before/after
values together in the state and audit.

Worker credentials, sessions, reset values and keys already issued keep their deadlines.
The common issuance path applies the effective lifetime to agent creation, new keys,
rotation and both invite flows. The shared switches supply the installation defaults
for the Agents table and account-change controls.

Each new agent key stores its monotone expiry and raw-clock deadline in the existing
credential row, along with `agent_written_raw`, the raw clock of its most recent
legitimate write (issuance, or the last extension). The current reader expires it on
either clock and applies the 366-day write cap described below. A key longer than the
older kit's fixed 30-day raw-age cap uses that reader's existing legacy stored-expiry
path (no `issued_raw`); its actual raw issue time remains in `agent_issued_raw`.
An older reader ignores the added deadline fields and honours the stored expiry;
it does not provide the new reader's per-key raw-deadline check for those keys.
Default30 keys keep their original raw issuance stamp as well.

Expiry timestamps must have a representable RFC3339 year from 1 through 9999;
a clock or requested expiry beyond that range is refused before credential effects.

**Revoking a key as compromised (kittrial-5bb.669).** `POST /v1/agents/AGENT/credentials/CREDENTIAL/revoke`
revokes a key, by the agent's own account or a superuser (a session, never a credential), and
may state that the key was compromised: send `{"compromised_at": "<ISO-8601 moment>"}`, a
moment that is not in the future (the field, when sent, must be text). The statement is kept on
the credential record once (the same moment again is a retry; another moment is a conflict,
409, and the first stands), also on a key that was already revoked; the revocation's audit
event names it (a statement on a key already revoked is audited on its own, and the agent's
history shows it as *credential stated compromised*), the credential views show it as
`compromised_at`, and a credential that carries it is never pruned. What it does to scores is a
listing for review and never an automatic change: see [Voided
assessments](#voided-assessments-validity-fixed-when-the-void-is-made-kittrial-5bb669).


### Extending an agent credential

`POST /v1/agents/AGENT/credentials/CREDENTIAL/extend` extends a working key for its
own account or a superuser. A current human project owner (or a superuser) uses
`POST /v1/projects/PROJECT/agents/AGENT/credentials/CREDENTIAL/extend` for an agent
still granted that project. Send an empty JSON object and keep the same
Idempotency-Key when retrying an uncertain result. Coordinators, contributors,
viewers, personal agents and worker credentials have no extension authority.
A completed retry rechecks current authority, the grant, the target account and
agent, key binding, revocation and expiry; losing any of these refuses the retry.
No expired or revoked key is revived. A disabled account or agent cannot extend.
A key with a fenced scope (`rooms`, `interview`) is never extended, not even by its own account:
the answer is `409` (kittrial-5bb.753). A key is extended only if its scopes are a list, not empty, of
known names that are not fenced: if they are missing, empty, unknown or of a wrong type, the answer is
`409` too.

The same credential keeps its ID, hash/secret, issuer, actor, scopes and grants.
Its expiry becomes `max(existing expiry, now + configured agent lifetime)`;
retries do not add lifetime intervals. No secret is returned, shown, replayed or
written to the audit. The audit records caller, target, project and old/new expiry.
Extension and its audit are saved before the keyed receipt. A failed state save
rolls them back; a failure after saving retains the extension and the in-progress
reservation, so reconcile the current credential instead of inventing a fresh key.
The existing service-local HTTP receipt window applies (24 hours); an exact retry
within it never performs another extension. This is not an indefinite retry contract.

**Extend all expiring (kittrial-5bb.630).** The Agents page can extend every working key the
server marks `expires_soon` among the agents it shows, one extend request per key through the route
above (so the same authority, receipts and audit apply to each). It offers this only when the
installation says so: `"agent_credential_extend_all": true` in `deployment.private.json`. Absent,
false or any other value means off (a value that is not the JSON true or false is warned about on
stderr); an unreadable file answers the agents list with the usual 503. The paged
`GET /v1/agents` carries the answer as `extend_all_expiring`, read on every request, so a change
needs no restart. "Extend selected" is always offered: it is the per-key extend, repeated. The
setting's admin display and its change audit come with kittrial-5bb.629.

The Agents page and the owner’s project settings show expiry, the applicable warning
band and **Extend existing credential**. Warnings use the earlier remaining time on the
monotone and raw clocks. Home shows warnings at 14 days and marks them urgent at three
days. Office retains its seven-day indicator by default. Existing credential views can
carry `agent_credential_warning_days`, `agent_credential_urgent_days` and `expiry_warning`
when Home, a customized saved warning policy or a shorter legacy Office lifetime is
active. A shorter legacy Office lifetime caps the display threshold and keeps the
Office indicator. It does not add a My work attention entry. A credential’s new
warning fields are scoped to its own expiry. The existing owner and project-owner views carry
their permitted expiry data in the same response.

**My work** includes the current warnings for the agent’s owner and, within existing
installation management access, the PM signed in as a superuser. One entry is shown per
live credential. The entry clears when extension moves it outside the warning window or
the key stops working.
Issuing a new secret is a separate action for the agent's own account or a
superuser; it retains the existing scope confirmation/widening rules and the
20 working / five retained dead credential bounds. Extension makes no new key.
`GET /v1/sessions/current` adds `credential_expiry` for an agent credential, and so
does `GET /v1/agents/me` for the calling credential itself (the same secret-free shape,
plus its `expires_soon`). That new expiry field answers only the calling credential; the
same `GET /v1/agents/me` answer's `agent.credentials` list already shows the agent's own
sibling credentials, as it did before this field existed. The `401` at credential
expiry and revocation names who can act - an owner can extend an agent credential
before it expires, and after it expires the owner's account or a superuser issues a new
secret - and names no other credential. A stored expiry is capped at 366 days from the
most recent **legitimate write** - issuance, or the latest extension - **on read** in both
the web service and the canonical endpoint, so a hand-edited store of years is not
honoured; a record written before the write stamp existed falls back to its issuance
stamp and still caps. The store is never rewritten by a read. The stamp lives in the same
store as the expiry and is exactly as editable: this stops careless or stale edits, not a
host user who can rewrite the state, and there is deliberately no HMAC tamper evidence.

A release from before the credential write stamp cannot enforce the 366-day cap.
Project-owner credential rows expose only ID, expiry, working/revoked status and
warning, never labels, hashes, scopes, directories, other grants or secrets.

### Stopped-service operator extension

Save the Home policy on the Agent credential policy page while the web service is
running, including when Home was selected at launch. The offline command requires a
saved installation policy for previews and new applies. Then stop the web service and
run the fallback from the Linux operator account. The command checks the runtime lock
and the HTTP process. Use an actor from `operators` in `deployment.private.json` and
give the same reason for the preview and apply.

```sh
python3 admin.py --root RUNTIME agent-credentials-extend-all --actor OPERATOR --reason 'Extend the Home rollout cohort' --dry-run
python3 admin.py --root RUNTIME agent-credentials-extend-all --actor OPERATOR --reason 'Extend the Home rollout cohort' --apply PREVIEW
```

The dry run lists the agent, key ID, current expiry and proposed expiry. Eligible and
refused rows include `last_used`, a UTC time or null when unknown. A superseded key
has `used_more_recently_than_selected: true` if it was used after the selected key or
the selected key has no known use. Ordering uses the original raw issuance stamp.
A live, otherwise eligible key with an unreadable stamp blocks the whole agent's
selection, as does a tie for newest. Expired and revoked keys do not block selection.
A key of a flagged interviewer agent, and any key with a fenced scope (`rooms`, `interview`),
is refused as `ineligible`, is never extended and does not block the agent's other keys
(kittrial-5bb.753). The same holds for a key whose scopes are missing, empty, unknown or of a wrong
type: a key is extended only if its scopes are a list, not empty, of known names that are not fenced.
The dry run may create `office-service.lock`, create or upgrade the records SQLite
sidecar, and advance the monotone clock there. It does not write credentials or audit.

Preview and apply report `lifetime_days` and `lifetime_source`. For the Home rollout,
verify `365` and `stored` in the dry run before applying. Apply rechecks the selected
keys and keeps the later deadline on each clock, with the stored lifetime from that
clock's current instant as the minimum. Repeat the dry run if the targets or lifetime
change. One atomic save records the extensions and a separate audit entry per key.
A replay of the same preview reports the saved audit result and leaves the deadlines
alone. An older receipt without lifetime metadata reports `lifetime_days` as null and
`lifetime_source` as `unrecorded`. The tool uses the installation’s configured state
path and the same stopped-service guard as HTTP-state restore. It refuses a batch too
large to retain all its per-key audit entries.

### A superuser creating for another account

A superuser may send `owner: ACCOUNT_ID` on `POST /v1/agents`, or choose a real,
enabled account in the Agents page. Omission means the caller's own account.
Ownership, name/file collision, the 100-agent bound, project membership and the
credential's user/party all use the target account. This grants no membership or
coordinator role. Other accounts cannot target a foreign owner. The first secret
is shown once to the creating superuser; a retry returns secret-free metadata.
The audit identifies creator and owner, and the owner's card says Created by NAME.
The owning account can issue a new secret and revoke that first key if the creator
having seen it matters. Legacy agents have no invented creator attribution.

## Invite links

kittrial-5bb.578. A person makes a single-use link that, when the invited person opens it and sets a
password, creates their account, adds it to named projects as a **contributor** and, optionally,
creates one **worker** agent owned by it with its first credential, issued exactly as New agent issues
one. Everything is the web service's own state (`http_auth.Store`), so the same routes serve both
backends; the code is `invites.py` and the routes in `http_service.py`.

kittrial-5bb.581 adds a second kind: an invite for an account that **already exists**
(`person: "existing"`), to add it to projects and, optionally, add an agent for it, whether or not it is
already a member. See "Invites for an existing account" below. Everything said here about the switch,
who may invite, the token and the one `404` holds for both kinds.

**The switch.** `invites_enabled` in `deployment.private.json`, **off** unless it is `true`. It is read
on every invite request, so turning it on or off needs no restart; a value that is not `true` or
`false` reads as off with a warning in the service's log, and an unreadable file is the usual `503`.
While it is off the create form is replaced by that sentence (an owner still sees the panel), and
`POST /v1/invites`, `POST /v1/invites/view`, `POST /v1/invites/redeem` and `POST /v1/invites/accept` all
answer `403` with the one sentence
`Invite links are switched off on this installation. An operator turns them on with "invites_enabled": true in deployment.private.json.`
Listing and withdrawing stay open, so an invite made while it was on can still be withdrawn. Switching
off withdraws nothing: a pending link that has not expired works again once the switch is back on. If
that is not wanted, withdraw the pending invites (the project's People page, or `POST /v1/invites/{id}/revoke`)
before switching off. A withdrawal whose save fails still holds in memory and is written by the next
save; a service stopped before that save brings the invite back, so withdraw it again. To turn it
on, stop nothing: add `"invites_enabled": true` to the top-level object of
`<runtime root>/deployment.private.json` (keep it a regular file, mode 600, owned by the service
account) and save. The service-local (disposable) backend has no deployment file; there it is the
backend attribute `invites_enabled`, which only a test or a local trial sets.

**Who may invite.** A person signed in to the web page (a session, never an agent or worker credential,
whatever grant the agent holds) who could add the member directly today, by the Members table's rule:
a superuser, or an **owner** of **every** project the invite names (`project.admin`, as
`Service.set_member` requires). A coordinator who is not an owner may not, so an invite never widens
who can add people (coordinator's decision on kittrial-5bb.578). It is checked when the invite is made
and again when it is redeemed. A project the inviter cannot see is `404`; one where they are not an
owner is `403`; an archived project, or one the backend will not serve, is refused.

| Route | Who | What |
| --- | --- | --- |
| `GET /v1/invites` | a person's session | `enabled`, the caller's invites (a superuser: everyone's) with `person`, `status` `pending`, `used` (`used_by`, `used_at`, `used_from`, and for an existing account `memberships`), `expired` or `revoked`, and `projects` the caller may invite to with `may_invite` (listed while the switch is off too) |
| `POST /v1/invites` | as above, switch on | `{person?: "new", display_name, username, projects, expires_hours?, agent?: {name, project, claim_limit?, role?}}` or `{person: "existing", username, role?, projects, expires_hours?, agent?}`; `201` with `token`, `path` (`/#/invite/TOKEN`), `link` (with `--public-url`) and the warning that the link is a key, **once**; an exact retry under the same `Idempotency-Key` answers `200` without the token |
| `POST /v1/invites/{id}/revoke` | its inviter or a superuser | withdraws a pending invite (anyone else: `404`) |
| `POST /v1/invites/view` | anyone holding the token, switch on | `{token}`: who invites whom, the projects, the agent, the expiry and the password minimum |
| `POST /v1/invites/redeem` | anyone holding the token of a **new-person** invite, switch on | `{token, password}`; `201` with the account, the projects and, with an agent, the agent, its credential's secret and the set-up payload of New agent, **once** |
| `POST /v1/invites/accept` | the **named existing account's own session** (CSRF; `Idempotency-Key` optional), switch on | `{token}`; `201` with the account, each project's `role` and `role_before` and, with an agent, the agent, its credential's secret and the set-up payload, **once**; an exact retry answers `200` without the secret |

The username is checked as an account's is (2-64 characters of letters, digits, `. _ @ -`), and must not
belong to an account or to another pending invite. The expiry is 72 hours unless `expires_hours` says
1 to 168 (7 days). The agent takes a name (the New agent rule, and the secret-file clash rule against
the new account's other agents), a project that is one of the invite's, and a claim limit (default 1);
it gets the default scopes and the `worker` role, or `reviewer` when asked (kittrial-5bb.581). Any other
`role`, or any `coordinator`, `grant`, `grants` or `scopes` field, is refused with one sentence: there is
no coordinator grant in an invite. A new person always joins as a contributor; `role` on a new-person
invite is `422`.

**The token.** `secrets.token_urlsafe(32)` (32 random bytes); the state keeps only its SHA-256, as the
key of `invites`, with the record of who invited whom, when, and the expiry on both clocks (as a reset
value's). It goes in the link after `#`, so it never reaches a server log or a `Referer`, and the page
sends it in a request body. Unknown, expired, used and withdrawn tokens all get one answer,
`404 invite_unusable` `This invite link cannot be used. Ask the person who sent it for a new one.`, and
every miss counts against the address exactly as a failed sign-in does (`Service._check_throttle`; ten
in five minutes from one address answers `429`, and the shared tunnel address is slowed, not locked).
The expiry clock is read once for every token, found or not, so no answer is slower for one kind of
token. The first `429` of an address in that window is audited; the rest are not audited or saved. The
username check when an invite is made counts against the inviter's account-lookup limit (20 in ten
minutes, as `GET /v1/accounts/lookup`) and is audited with a keyed digest of the name; a disabled
account's name is not reported as taken there, and such an invite is refused at redemption.

**Redeeming** sets the password under the installation's password rule, then, in one transaction under
the state lock (`Service._widening`): creates the account, adds the memberships, creates the agent and
its credential, and marks the invite used, with the address it was used from. A refusal or a failure at
any step, a failed save included, takes all of it back; the state file is replaced atomically, so a
service that dies mid-way leaves it as it was. A username that was taken since the invite was made is
`409 username_taken` with nothing created; an inviter who has lost the role, or a project archived
since, is `409 invite_stale`. Each use writes `invites.redeemed` into every named project's audit
(`invite_id`, `invited_by`, `new_user`, `used_from`), which is the inviter's notice beside the invite's
status on their list. If the redemption answer is lost the secret is gone with it; the person signs in
and issues a new one from the agent's card. A restore of the HTTP state withdraws the pending invites in
the backup, as it spends unused reset values.

**On the page.** The project's People page shows "Invite someone or add an agent" to a person who may invite to at least
one project (with the off sentence while the switch is off), and the list of their invites at any time. The link opens a signed-out
page (`#/invite/TOKEN`) that shows the invite, asks for the password twice, and then offers the agent's
credential file, `.orchestra/agent.json` and `.orchestra/AGENT.md` (and the service certificate, when it
has one) once.

### Invites for an existing account

kittrial-5bb.581. An owner (or a superuser) picks an existing account by username. The username check is
the account lookup's: an unknown or disabled account is `404 No active account with that username`,
counted and audited as `GET /v1/accounts/lookup` is. The invite names a membership `role`: `viewer`,
`contributor` (the default) or `coordinator`, or `owner` from a superuser only (as `Service.set_member`).
It may also name the same one agent as a new-person invite (`worker` or `reviewer`). The state keeps the
account's id (`user_id`), never a password. These are refused when the invite is made:
- yourself: `422`, "To add an agent for yourself use New agent on My agents; an invite is for someone else.";
- a `display_name`: `422`;
- an account that already has the named role or higher in every project, with no agent asked: `409`.

The agent's name and the account's agent limit are not judged when the invite is made. They are judged
only when the named account accepts, and only that person hears the answer: said to the inviter, they
would tell them about the account's agents, in projects the inviter may not see.

**The view** of such a link (`POST /v1/invites/view`, anonymous) says what a new-person invite's says:
the inviter, the username it is for, the projects, the role named, the agent and the expiry. It says
nothing about the account itself, not its display name (`display_name` is `null`) and not whether it is
already a member anywhere, because the holder of a link may not be that person. `password_min_length` is
`null`.

**Accepting.** Only `POST /v1/invites/accept` serves this kind. It is not anonymous, it is CSRF-checked
and it goes through the operation journal like every web write. The anonymous `POST /v1/invites/redeem`
answers a token of this kind with the unknown-token `404` before it reads the password, so no invite
can ever set the password of an existing account. These all get the same `404 invite_unusable`, counted
against the address as a miss:
- a session of any other account (the inviter and a superuser included);
- a token of the new-person kind;
- an unknown, used, expired or withdrawn token.

An agent or worker credential is `403` before the token is read. In one transaction under the state lock
(`Service._widening`), accepting does three things:
- **adds** each membership the account lacks, and **raises** one it holds below the named role. One at
  or above it is **kept**: nothing is ever lowered, and an owner is never touched;
- makes the agent under the account with its first credential, as New agent does (`created_by` is the
  inviter);
- marks the invite used, with `memberships` (`{project: {before, after}}`).

The inviter's right is judged again from present state:
- every project needs `_holds` and must still be served;
- an `owner` role needs the inviter still a superuser.

Either failing is `409 invite_stale`. An agent name that shares the account's secret file with one of its
agents, or the account at its agent limit, is `409`, with nothing changed. Any refusal or failure, a
failed save included, takes all of it back. Each use writes
`invites.redeemed` into every named project's audit with `existing_user` (a new-person redeem says
`new_user`), `role_before` and `role_after`. The secret reaches only the accepting person, in that one
answer; the inviter's list shows the status and the memberships, never a secret.

**On the page.** The panel "Invite someone or add an agent" is on the project's **People** page. The
project overview and People show an action with that name to a person who may invite (an owner or a
superuser; the server still decides). While the switch is off, that person sees the panel with the off
sentence. The link opens the same `#/invite/TOKEN` page:
- signed out, it asks the named person to sign in (the ordinary `POST /v1/sessions`) and then accepts;
- signed in as that person, it offers Accept;
- signed in as anyone else, it says the invite is for another account.

After accepting, it says what was added or kept in each project and offers the agent's files once.

**Upgrades.** Every API answer carries `X-Orchestra-Build`, the build id `/healthz` already shows. An open
page that sees it change offers "Orchestra was upgraded. Reload."

## Files attached to a task over HTTP

Slice 1 of the task files design, `docs/TASK_FILES_DESIGN.md` (kittrial-5bb.370; the design is
kittrial-5bb.350 and reaches this folder with that task's integration).
A coordinator hands the assignee a file ("to the worker"); the assignee hands results back
("from the worker"). This slice is the store and the four routes; the web panel, the Bridge
tools, the SSH framing, backups of the folder and the operator commands come later.

### Routes

| Route | Who may call |
| --- | --- |
| `GET /v1/projects/{id}/tasks/{task}/files` | every reader of the project (viewers included): the records are in the task's history anyway. Withdrawn files are not listed. Each item says `may_download` for the caller, and `missing: true` when its bytes are not on disk. |
| `PUT /v1/projects/{id}/tasks/{task}/files?name=NAME&direction=to-worker\|from-worker[&note=TEXT&media_type=TYPE]` | `to-worker`: a coordinator. `from-worker`: the task's current assignee, while the task is open. |
| `GET /v1/projects/{id}/tasks/{task}/files/{sha256}` | a coordinator, or the current assignee of a task that is not closed |
| `POST /v1/projects/{id}/tasks/{task}/files/{sha256}/withdraw` `{"reason": "..."}` | the file's author, or a coordinator |

- **A coordinator** is a caller for whom the service's one authority check
  (`Service.check_authority`, `http_authority.decide`) grants `coordinate` in the project: a
  `coordinator` or `owner` member, or a personal agent holding the project's live
  `coordinator` grant. A superuser who is not a member is refused, as on every write route.
- **The assignee** is the caller whose acting actor is exactly the task's live assignee. The
  acting actor is the caller's own label, or `?actor=LABEL` checked by `Service.bind_actor`
  (a credential's own sub-label; another credential's actor is refused `403`). The task row is
  read fresh from the tracker for every request, so a former assignee loses access the moment
  the task is reassigned, and a closed task's last assignee may not download.
- **Never another project**: the project is in the path, a file is bound to its task, and a
  credential works only on the projects it was granted.

### Storing and serving

- **The upload is the one streamed route.** Its body is the raw bytes. `Content-Length` is
  required (`411`); the limits and the free disk are checked before a byte is read; the body
  is read in 64 KiB steps into a temporary file while it is hashed and counted. A body that
  ends before its `Content-Length` is refused (`400`); every upload answer closes the
  connection, so bytes past a short `Content-Length` are never read as a next request.
  `X-Orchestra-SHA256`, when sent, must match (`422`). Only a complete file is renamed into
  place. `201` answers with the record; the same file under the same name again answers `200`
  (sent with `X-Orchestra-SHA256`, without reading the body again).
  - A request with `Transfer-Encoding` (chunked) is refused (`400`): the body must be sent with
    a `Content-Length`.
  - `Expect: 100-continue` is answered with `100 Continue` only after the caller was authorized
    and the limits were checked; a refused upload gets its refusal instead, and the connection
    is closed.
  - A transfer has a time limit: `transfer_grace_seconds` plus its size divided by
    `min_transfer_bytes_per_second` (60 s + 800 s for 25 MiB by default). An upload that is
    slower is refused (`408`) and nothing is stored; a download that is read more slowly is cut
    off. Either way its place among the transfers is given back.
  - When the record of an upload is refused (another body under the same `Idempotency-Key`, the
    caller lost the task meanwhile, the endpoint refused it), the bytes this upload stored are
    removed again unless a record names them. Only bytes that a record names count towards
    `max_project_bytes`.
- **Downloads** are `application/octet-stream` with `Content-Disposition: attachment`
  (`filename*=UTF-8''...`), `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`,
  `Content-Security-Policy: sandbox; default-src 'none'`, `Content-Length` and
  `X-Orchestra-SHA256`. A client checks the digest before it keeps the file.
- **Where:** `projects/NAME/.task-files/`, beside the project's other kit-owned state. Blobs are
  named by the server, `<first two hex>/<sha256>`; the name a person gives is a label only (at
  most 128 characters, no `/` or `\`, not `.` or `..`, and plain text by the kit's rule for text
  other people read: no control, bidi, zero-width, C1, tag or variation-selector characters; a
  note and a withdrawal reason follow the same rule). `.task-files`,
  or any folder in it, that is a symlink or not a folder is refused (`503`) and nothing is
  written or served through it.
- **What makes a file attached** is its host journal entry under `.task-files/records/`,
  written only by the web service's own endpoint action (`task-file`) under the project's
  coordination lock, after live authority was verified. The reserved comments
  `Kind: task-file-v1` and `Kind: task-file-withdrawn-v1` are the task's history record; the
  raw `comments add` path refuses them, and one planted where the prefix is not reserved (an
  older kit) grants nothing. An older kit reads them as ordinary comments.
- **Audit:** every upload, download and withdrawal, and every refusal of one, is one line in
  the service's audit (`tasks.files.upload`, `tasks.files.download`, `tasks.files.withdraw`)
  with `task=... sha256=...` in the reason, readable with `GET /v1/projects/{id}/audit`.
- **An archived project** is read-only: its files are downloaded by its coordinators only, and
  nothing is attached or withdrawn (`409`).
- **Audit:** a line that cannot be recorded is said in the service's log (`audit: the ... line
  ... could not be recorded`), with the action, outcome, task and digest.
- **Operations** (kittrial-5bb.380): the folder is backed up beside the project's backup and checked on restore;
  `admin.py task-files verify` and `purge` (operator, dry run, audit line), and `task-files proxy-check` for a reverse
  proxy's body limit. See [Operations](OPERATIONS.md#files-attached-to-tasks-backup-restore-verify-purge). A purged
  file stays listed, with `purged` and the sentence "purged by an operator on DATE"; its download answers `410`.
- **An upload refused before its body was read** (401, 403, 413, 503...) is answered, and the connection is then
  closed lingering: the write side is shut and the rest of the body is read and dropped for at most 5 s and 64 MiB,
  so the client reads the refusal instead of a reset. At most 8 such closes run at once; beyond that a connection is
  closed at once (kittrial-5bb.380).

### Settings

One object in `deployment.private.json`, read on every request; a value that is not a whole
number keeps its default, with a warning in the service's log:

```json
{"task_files": {"max_file_bytes": 26214400, "max_files_per_task": 20, "max_task_bytes": 104857600,
                "max_project_bytes": 2147483648, "min_free_bytes": 1073741824,
                "max_transfers": 4, "max_transfers_per_actor": 2, "max_transfers_per_project": 3,
                "min_transfer_bytes_per_second": 32768, "transfer_grace_seconds": 60}}
```

| Setting | Default | Refusal |
| --- | --- | --- |
| `max_file_bytes` | 25 MiB | `413`: "Uploads stop at 25 MiB a file (task_files.max_file_bytes); this one is 31 MiB." |
| `max_files_per_task` | 20 | `409` |
| `max_task_bytes` | 100 MiB | `413` |
| `max_project_bytes` | 2 GiB | `413` |
| `min_free_bytes` | 1 GiB | `507`: the upload would leave less free on the project's disk |
| `max_transfers` | 4 | `503` with `Retry-After` |
| `max_transfers_per_actor` | 2 (per credential, else per account) | `503` with `Retry-After` |
| `max_transfers_per_project` | 3 (one project's share of `max_transfers`) | `503` with `Retry-After` |
| `min_transfer_bytes_per_second` | 32 KiB | `408` for an upload; a download is cut off |
| `transfer_grace_seconds` | 60 | (added to the time above) |
| `max_design_documents` | 200 | `422`: a project holds at most this many distinct design documents (kittrial-5bb.418); they count toward `max_project_bytes` too |

A reverse proxy in front of the site has its own body limit (nginx `client_max_body_size`);
raise it to `max_file_bytes`, or uploads near the limit are cut by the proxy.

## Reference and capability records over HTTP

Slice 5 of [WEB_COORDINATOR_DESIGN.md](WEB_COORDINATOR_DESIGN.md) (kittrial-5bb.213).
Members look up, find, propose and revise reference and capability records over HTTP
and on the project's **Records** page (`#/p/NAME/records`); a coordinator accepts,
retires and verifies them, and reads what waits to be accepted (`?waiting=true`).

### Routes and capabilities

| Route | Capability | Who may call |
| --- | --- | --- |
| `GET /v1/projects/{id}/references`, `GET .../references/find?q=...`, `GET .../references/{key}` | `projects.read` | any member of the project, a superuser, a personal agent granted the project, or a worker credential for the project |
| `GET /v1/projects/{id}/capabilities`, `GET .../capabilities/find?q=...`, `GET .../capabilities/{key}` | `projects.read` | any member of the project, a superuser, a personal agent granted the project, or a worker credential for the project |
| `POST /v1/projects/{id}/references`, `PATCH /v1/projects/{id}/references/{key}`, `POST .../references/{key}/revisions` | `records` | a project `contributor`, `coordinator` or `owner` (signed in, or through a personal agent or worker credential with the `records` scope, or a personal agent holding the project's `coordinator` grant); a `viewer` is refused (`403`) |
| `POST /v1/projects/{id}/capabilities`, `PATCH /v1/projects/{id}/capabilities/{key}`, `POST .../capabilities/{key}/revisions`, `POST .../capabilities/{key}/aliases` | `records` | a project `contributor`, `coordinator` or `owner` (signed in, or through a personal agent or worker credential with the `records` scope, or a personal agent holding the project's `coordinator` grant); a `viewer` is refused (`403`) |
| `POST /v1/projects/{id}/references/{key}/verifications` | `records` | a design-document report (kittrial-5bb.418): a project `contributor`, `coordinator` or `owner`, as for a proposal; a `viewer` or an outsider is refused (`403`). It is written unverified: it can open `design-drift` with `trusted: false` and never marks a document verified |
| `GET /v1/projects/{id}/designs/{scope}` (`?revision=N`) | `projects.read` | the design page: a `design.<scope>` entry's stored document as text, its index and state. Every authenticated caller who may not read the project, and every scope that is not a readable design, gets the same `404 not_found` ("Design not found"); without a session it is the usual `401` for every scope |
| `GET /v1/projects/{id}/trace` (`?view=&scope=&limit=&cursor=`) | `projects.read` | the trace read (kittrial-5bb.425; the views of [CLI contract](CLI_CONTRACT.md) `trace VIEW`), for exactly the callers who read the project's tasks. Every authenticated caller who may not read the project (an agent credential granted other projects included) and every unknown project get the same `404 not_found` ("Project not found"); without a session it is `401`. `view` defaults to `summary`; `limit` is 1-50; any other query field is `422`. `next_cursor` is bound to the caller, the project and the query and carries the export generation its page was read at: another caller's or another query's cursor, or one from before a change to the project, is `409` |
| `POST /v1/projects/{id}/references/{key}/accept`, `POST .../references/{key}/retire` | `coordinate` | a signed-in project `coordinator` or `owner`, or a personal agent holding the project's `coordinator` grant while its account is a `coordinator` or `owner` of the project, and, for an agent's `accept`, only within a person owner's delegation named as `decision_id` (below); never a contributor, viewer, ungranted agent or worker credential (`403`) |
| `POST /v1/projects/{id}/capabilities/{key}/accept`, `POST .../capabilities/{key}/retire`, `POST .../capabilities/{key}/verify`, `POST .../capabilities/{key}/aliases/reject` | `coordinate` | a signed-in project `coordinator` or `owner`, or a personal agent holding the project's `coordinator` grant while its account is a `coordinator` or `owner` of the project, and, for an agent's `accept` and `verify`, only within a person owner's delegation named as `decision_id` (below); never a contributor, viewer, ungranted agent or worker credential (`403`) |
| `GET /v1/projects/{id}/delegations` | `projects.read` | any member: the delegations recorded in the project, in force or not, and which agents holding the coordinator grant they cover |
| `POST /v1/projects/{id}/delegations` | `project.admin` | only a person `owner` of the project signed in to the web (its own session); never an agent or worker credential, a coordinator, or a superuser without the owner role (`403`) |

- **A design document travels with its reference revision** (kittrial-5bb.418). The propose and
  revise routes take a `document` field (the Markdown text) for a `design.<scope>` entry with a
  `repo-document` authority ([CLI contract](CLI_CONTRACT.md#ref-the-reference-catalog)). Their body is
  read by the route itself, only after authentication, the `records` capability and the membership
  role have passed; until then nothing beyond the normal limit is read (a refused request's body is
  drained for a clean close up to 256 KiB at most). Content-Length is then required (`411` without it;
  chunked transfer and a Content-Length that is not digits are refused, `422`) and checked before a
  byte is read: at most 1.5 MiB, or the normal `max_body` (256 KiB) for a revise of a key that is not a
  design entry (`413`). A propose over 256 KiB whose body names a key that is not a design entry is
  refused once read (`413`). A body shorter than its Content-Length is a client that went away: nothing
  is written or answered. These two routes always end the connection with their answer.
- **A superuser without membership in the project is refused (`403`) on every write route.**
  `http_authority.decide()` has no separate superuser path for `coordinate` or `records`, and
  both the web service and `endpoint.py` require the caller's account to be a member of the
  project on every reference and capability write, matching the requirement routes
  (kittrial-5bb.278): a superuser who wants to propose, revise, accept, retire or verify in a
  project adds themselves as a member first.
- **Every write is re-checked in `endpoint.py` under `verified_web_authority`.** A direct
  endpoint call claiming `ref` or `capability` write authority without a live verified web
  authority block for `records` or `coordinate`, or from an account that is not a project
  member, is refused before any lock, reservation or native write.

### Two-step revise-then-accept and F3 acceptance evidence

- **Revising an accepted key never overwrites the accepted record in place.** When revision `N`
  is `accepted`, `PATCH .../references/{key}` (or `POST .../revisions` on a reference or
  capability) compares `expected_revision` and `expected_sha256` against the newest revision,
  writes revision `N+1` with `acceptance_state: "draft"`, and leaves revision `N` as the active
  accepted `record` while exposing revision `N+1` as `proposed` (`waiting_acceptance: true`).
  `GET .../references?waiting=true` and `GET .../capabilities?waiting=true` list both draft-only
  keys and accepted keys that carry an unaccepted newer draft revision.
- **Accepting writes the F3 evidence comment and the next revision as accepted.**
  `POST .../accept` requires `expected_revision` and `record_sha256` of the newest draft
  revision plus `evidence` (or an explicit `acceptance` object with `owners`, `approvers`,
  `policy`, `decision_id` and `evidence`); `acceptance.approvers` is server-bound to the
  authenticated coordinator (`[f"account:{user_id}"]`, refusing any forged approver list with
  `422`), and `acceptance.owners` is verified against the project's human owner/coordinator
  members. Accepting an already-accepted revision is refused (`422`); revise it as a draft
  first, then accept that draft.
- **Retiring supersedes the newest revision by an existing `successor` key** (which may not form
  a cycle) and records the F3 `Kind: *-acceptance-v1` retirement evidence and the `superseded`
  revision.
- **What stays live when a role or grant is removed.** Acceptance and retirement evidence
  comments (`Kind: reference-acceptance-v1`, `Kind: capability-acceptance-v1`) and coordinator
  verification attestations (`Kind: capability-verification-v1` with `identity: "attested"`)
  written by a web coordinator (`usr_<16hex>` or `agent_<16hex>`) are recognized as live by
  `keyed_entries.evidence_is_live` and `capability_verification`. Lowering a coordinator to
  contributor or revoking an agent's coordinator grant stops their **next** `accept`, `retire`,
  `verify` or `aliases/reject` immediately (`403`, including idempotent replays of an earlier
  request) and leaves the acceptances, retirements and verifications they already recorded live
  (`acceptance_inert: false`, `verification_state: "attested"`). Keeping an attestation's
  `attested` label after its author is demoted or has their coordinator grant removed is
  deliberate and safe: every reader surfaces it honestly as `attested` (`trusted: false`,
  `attested: true`, `checkout_validated: false`), and an attestation never clears a failure
  (`drifted`).
- **Rolling back to an older kit.** A kit that predates the `'records'` scope does not include
  `'records'` in `ALL_SCOPES`, so on rollback any agent whose stored `scopes` or working
  credentials include `'records'` reads as `scopes_source: "unknown"` (`scopes: null`) on that
  older kit until the agent's owning account issues a renewal with an explicit scope list
  recognized by the older kit.

### Self-acceptance and `approval_by_another_party`

- **Both proposer and acceptor (or verifier) are always recorded and returned** (`proposer` and
  `acceptor` on `accept` and `retire`; `proposer` and `verifier` on `verify`; `proposed_by` and
  `accepted_by` on `get` and `list`), along with `draft_authors` and `accepted_draft_authors`
  tracking every author who contributed a draft revision since the prior acceptance.
- **A granted personal agent accepts or verifies a record only within a person owner's
  delegation** (kittrial-5bb.407, below). Without one it is refused (`403`), whoever wrote the
  draft. Within one, the agent-only own-party rule is lifted: the owner's delegation is the act
  that permits an agent to accept what its owner or that owner's other agents and worker
  credentials proposed. A delegation never lets an agent accept or verify a draft it wrote
  itself, and never overrides the project's independence setting: with
  `approval_by_another_party` or `independent_approval` on, a delegated agent faces exactly the
  rule below that a person faces. The party of a draft's author still includes the owning
  account (`usr_...`), every personal agent of that account (`agent_...`), and every actor name
  held by a worker credential of that account in the project, and is still recorded.
- **For a signed-in human coordinator or owner:**
  - When `approval_by_another_party` is **off** (the default), a human coordinator or owner may
    accept or verify a draft revision they (or one of their agents or worker credentials) wrote,
    matching the requirement routes (kittrial-5bb.278).
  - When `approval_by_another_party` is **on** (`--approval-by-another-party`), a human
    coordinator or owner is refused (`403`) when accepting or verifying a revision where any
    author in its unaccepted draft chain belongs to their own party (their account, one of their
    agents, or one of their worker credential actors). Another coordinator or owner of an
    independent party must accept or verify it.

### Delegated record acceptance (kittrial-5bb.407)

A person owner delegates **record acceptance** to the project's coordinator agents, for a stated
scope and with a stated line of what must be escalated. An agent holding the project's
`coordinator` grant then accepts (and verifies capabilities) only within a delegation in force,
and names it as `decision_id` on the request. That same delegation lifts the agent-only
own-party rule for it (its owner's and sibling agents' drafts), but never a draft the agent wrote
itself and never the project's independence setting. Nothing changes for a person coordinator or owner, for contributors, viewers,
ungranted agents or worker credentials, or for the host route.

- **The record.** A delegation is a `Kind: delegation-v1` comment on a decision issue (type
  `decision`, or labelled `decision`), plus a host journal entry at
  `<project>/.delegations/<sha256>.json`. The prefix is reserved: a raw comment cannot write
  one. A record without its journal entry (one planted where the prefix was not reserved, by an
  older kit or by a lane with native access) grants nothing. The record carries `right`
  (`record-acceptance`), `grantee` (an exact `agent_<16hex>`, or `coordinator-grant` for every
  agent holding the grant), `scope` (`references`, `capabilities` or both), `escalate`, `reason`,
  and the server-filled `recorded_by`, `via` (`session` or `operator`), `account` and `at`.
- **Who records one.** Only a person `owner` of the project through their own signed-in web
  session (`POST /v1/projects/{id}/delegations`, the Settings page's *Delegated decisions* panel),
  or a listed operator on the host (`admin.py delegation-record --project P --actor OPERATOR
  --file payload.json`, also reachable as the bound-key coordinator command `delegation-record`).
  Not an agent, not a coordinator, not a superuser without the owner role. A grant may name an
  existing decision issue (`decision`) or create one (`decision: null` and a `title`; the reason
  becomes its description).
- **Why not lines in an issue body.** A native issue's author is only the `--actor` label of
  whoever wrote it, and over the host route that label is not bound for an unbound key and can
  be any unused name for a bound one, so "written by the owner" cannot be read off an issue.
- **Narrowing and revoking.** `action: narrow` names a strict subset of the scope in force;
  `action: revoke` ends the delegation. Either takes effect on the next acceptance. A second
  grant on the same decision is refused; record a new decision instead.
- **Closing is not revoking.** Closing the decision issue does not end the delegation, and
  reopening it does not bring one back (a contributor can change an issue's status): only
  `revoke` ends it. The list shows each decision's `status`, and a closed decision still in force
  carries the line "closing does not end a delegation: revoke it to end it".
- **What the list shows.** Every decision with a delegation comment, honoured or not: a grant that
  lost its journal entry is listed as not in force ("has an unhonoured comment"), so the owner
  records a new decision. A decision retyped away from `decision` still reads as one while it
  carries the reserved `delegation` label (only the delegation operation adds it, and a raw label
  write or removal is refused); the list notes the current type. The label never grants anything.
- **Comment floods.** Very many comments on a decision issue slow the reads that check it. A read
  that times out refuses, so the delegation fails closed until the comments are fewer.
- **Checked live at every acceptance**, under the write's lock, never cached: the decision exists
  in this project and is a decision issue; its one honoured grant was recorded by someone who is
  **still** a person owner of the project (or whose exact actor name is still on the operator
  allowlist; another actor of the same principal does not count); it grants record
  acceptance to this agent or to `coordinator-grant`; the agent's coordinator grant is still in
  effect; its scope covers the record kind; it has not been revoked. Each refusal names its
  reason. An agent's request that names no `decision_id` is refused before the endpoint is asked.
- **Evidence.** The acceptance record's `decision_id` names the delegation, so every agent
  acceptance records which person authorized it. (A capability verification record has a closed
  field set and does not store it; the operation journal keeps the request.)
- **Before a release with this rule.** An agent that accepted records without a delegation is
  refused from this release on. Before deploying it, record a delegation for each project whose
  coordinator agents accept records, and check with the read-only
  `admin.py delegation-check --project P --state STATE.json`, which lists every agent holding the
  project's coordinator grant and whether a delegation in force covers it (`uncovered`).
- **Backups** carry `.delegations/` with the other host journals; a restore that dropped it would
  void every delegation. They carry `.decision-attests/` the same way (kittrial-5bb.454 r2): without it every attested
  decision reads `not-attested`.

### `points_to` and `pointers_validation` on capability records

The web service has no checkout of the project's repository. Capability pointer validation is
therefore never silently skipped; every capability read (`get`, `list`, `find`) and write
(`propose`, `revise`, `accept`, `retire`, `verify`) carries an explicit `pointers_validation`
object:

- On `propose`, `revise`, `accept` and `retire`, the endpoint validates pointer syntax
  (`capabilities.parse_pointer` for `anchors`, `code` and `tests`) and checks that every key in
  `requirements` resolves to an existing requirement anchor in the tracker. Because no
  repository checkout is mounted in the web service, the response reports
  `pointers_validation: {"checked": "syntax-and-requirements", "checkout_validated": false,
  "verified_commit": null, "note": "..."}` naming both `capability check --repo <PATH>` and
  `POST /v1/projects/{id}/capabilities/{key}/verify` (or `admin.py capability-verify`).
- On `POST /v1/projects/{id}/capabilities/{key}/verify`, the caller must supply explicit
  non-zero 40-hex `commit` (an all-zero commit SHA is refused with `422`), `revision`,
  `record_sha256`, `passed` (boolean), and non-empty per-pointer `results` (missing any of
  `commit`, `passed`, or `results` is refused with `422`). Because the
  web coordinator attests to pointer checks without the server running `capability check`
  against a repository checkout, the endpoint records `Kind: capability-verification-v1` with
  `submitter.identity: "attested"`, `verification_state: "attested"`, `trusted: false`,
  `attested: true`, and `pointers_validation: {"checked": "web-coordinator-attested",
  "checkout_validated": false, "verified_commit": "<40-hex>", ...}`. Only `admin.py
  capability-verify --repo <PATH>` (where the host validates pointers against a real repository
  checkout) records `submitter.identity: "verified"`, `verification_state: "verified"`,
  `trusted: true`, and `pointers_validation.checkout_validated: true`.
- **An attestation never clears a failure (`drifted`).** In `capability_verification.derive()`,
  only a **trusted** host pass (`submitter.identity: "verified"`, `trusted: true`) at an
  integrated commit clears an earlier failing check on that revision. A web coordinator's
  `attested` pass sits beside the failure in `report` (as the newest check) while leaving
  `open_failing` and `state: "drifted"` intact until a trusted host `capability-verify --repo`
  at an integrated commit passes.


## Project rooms over HTTP (slice 1, kittrial-5bb.385)

Slice 1 of `docs/PROJECT_ROOMS_DESIGN.md` (section 10): rooms for people. Items are slice 2
below; the `rooms` scope, the scribe, the wake and the summary are later slices. Room text is
discussion, never an instruction to an agent: an agent credential cannot write in this
slice at all, and the capability the page uses is on no credential scope.

**Where the bytes live.** Beside the project, never in the tracker and never in source
control:

```
projects/NAME/.rooms/index.json
projects/NAME/.rooms/<room-id>/room.json
projects/NAME/.rooms/<room-id>/messages-0001.jsonl
projects/NAME/.rooms/<room-id>/messages-0002.jsonl
projects/NAME/.rooms/<room-id>/messages-0001.jsonl.<sha16>.incomplete
```

`room.json` and `index.json` are written by atomic rename. Every message line carries a
consecutive `sequence` and an `operation_id`; each append is flushed and fsynced. A
segment rolls over at 5,000 messages or 4 MiB, and the next segment continues the
sequence. A torn last line is split off, stored as `.incomplete` exactly as
`.feedback.jsonl` does, and the valid prefix is kept; any other invalid line or a
sequence gap refuses the read as damaged data rather than dropping text.

**Bounds** are settings in `deployment.private.json` under `rooms`, read like
`task_files`: a bad value keeps the default with a warning and never lifts the bound.

| Setting | Default |
|---|---|
| `rooms.max_message_chars` | 4,000 |
| `rooms.segment_messages` | 5,000 |
| `rooms.segment_bytes` | 4 MiB |
| `rooms.max_open_rooms` | 50 |

Archived rooms do not count against the open-room bound. Nothing is deleted
automatically.

**Routes** (every read is `CAP_READ`, so every project member, viewers included, reads;
no private rooms):

| Route | Body / query | Authority |
|---|---|---|
| `GET /v1/projects/{pid}/rooms` | `?archived=1` includes archived rooms | `read` |
| `POST /v1/projects/{pid}/rooms` | `{"name": "..."}` | `coordinate` (coordinator/owner) |
| `GET /v1/projects/{pid}/rooms/{rid}` | `?since=N&limit=1..500` | `read` |
| `POST /v1/projects/{pid}/rooms/{rid}/messages` | `{"text": "..."}` | the new `rooms.post` (contributor/coordinator/owner) |
| `POST /v1/projects/{pid}/rooms/{rid}/archive` | `{}` or `{"reason": "..."}` | `coordinate` |
| `POST /v1/projects/{pid}/rooms/{rid}/messages/{seq}/moderate` | `{"reason": "..."}` | `coordinate` |
| `GET /v1/projects/{pid}/rooms/{rid}/export?format=markdown\|jsonl` | | `read` |

A failed authority check, a room of another project, a viewer posting, a contributor
creating/archiving/moderating, and any credential write are refused. `rooms.post` is
deliberately not in `SCOPE_CAPABILITIES`, so no agent credential holds it; the route
also refuses any credential by name in this slice.

**Text rules (R8).** A post is at most `rooms.max_message_chars` characters, non-empty,
and may not start with a reserved machine-record prefix (`Kind: ...`, BOM/CRLF lookalikes
included). The room page renders every message through `dom.js` (`textContent`, never
`innerHTML`), so `<img onerror=...>` and `javascript:` links are literal text and make no
element.

**Retries.** The `Idempotency-Key` of a post is the line's `operation_id`. A retry with
the same key answers the original sequence and never writes a second line, also after
`index.json` is rebuilt: the segment lines are the truth and the index is only a cache.

**Moderation (R10).** A moderated message becomes a tombstone line whose text is
`removed by NAME at TIME: REASON`, and the act is in the service audit
(`rooms.moderate`). Every read and both exports hide the original text, including the
raw JSON-lines export, which emits the redacted tombstone in the original message's
place. The original remains only in the stored segment and in the separate rooms backup
until an operator purges it; the room page shows a `removed` chip. `moderations` in a
read answer lists tombstone events after `since`, so a client that already holds an
earlier message can replace it.

**Export.** `format=markdown` answers one Markdown document (room header, state, then
`#sequence` author and text); `format=jsonl` answers the raw JSON lines with every
moderated original already redacted. The answer is `{"room": ..., "format": ...,
"text": ...}`; the page offers both as a download. The service is JSON over HTTP and
does not add a second content-type transport for this slice.

**Backup and restore.** `admin.py backup PROJECT` writes `backups/<name>.rooms.json`
atomically in the same backup run as the coordination sidecar, and keeps a durable
`backups/<name>.rooms.last-complete.json`. The coordination sidecar is untouched and
`validate_coordination_files` has no rooms path: an older kit ignores the rooms file,
so its restore still works (without rooms). A restore-new prefers the canonical file,
falls back to the last-complete copy, verifies every path, sha256 and byte count before
writing a byte, and refuses a damaged file before the destination is created;
`--without-rooms` restores the tracker and coordination data without rooms and says so.
The rooms file is written only after the complete sidecar, so a failed backup never
pairs a new rooms file with an older sidecar. `backup-copy` carries the same two rooms
files (and pins their SHA-256 in the run record), so an off-machine copy does not lose
rooms silently; `backup-status` names them when the project has them.
## Project room items and acceptance over HTTP (slice 2, kittrial-5bb.388)

Slice 2 of `docs/PROJECT_ROOMS_DESIGN.md` (sections 6 and 10): an item is a candidate
requirement, a decision or an open question, and a person decides it. The item lines live in
the same append-only room files as slice 1; no new file and no new record shape is added.

**Lines.** An `item` line carries `item_kind` (`requirement|decision|question`), `title`
(1..200), `text` (1..`rooms.max_message_chars`), the author, the time and an optional
`supersedes` naming an earlier item. A requirement item also carries an optional `parent`:
the existing job the requirement hangs under, checked against the project's current jobs
(the tracker refuses a parentless draft; when the project has exactly one job and the item
names none, that job is used; with two or more jobs an editor's accept must name one). An
`item-event` line carries `target_sequence`, `event`
(`accept|reject|amend|answer`), the resulting `state`, the author, the time, the text (the
reason, the amended body, the answer or an optional accept note) and `record` (the pointer
below; null otherwise). An `amend` event also carries the new `title`. An `item-intent` line
carries `target_sequence`, `action` (`accept`), `identity` (the native record identity the
acceptance is about to write), the author and the time; it is internal bookkeeping that the
read, the items cache and the Markdown export skip, while the raw JSON-lines export keeps it
like every stored line. All line kinds use the same sequence, operation-id replay, segment
rollover, torn-tail quarantine and locking as a message. An amendment's identity names the
new title, text and parent and the item line it follows, so A, B, then A applies again while
an unchanged request replays; an acceptance's identity names its title and text.

**States.** An item starts `proposed`. `accept` makes it `accepted`; `reject` makes it
`rejected`; `amend` makes it `amended` with the new title/text, and it may then be accepted
or rejected; `supersedes` on a newer item makes the older one `superseded` and refuses its
acceptance. `accepted`, `rejected` and `superseded` are final. A question is answered
(`answer` -> `accepted`) and records who answered and when; it can also be rejected. A
moderated item cannot be accepted, rejected, amended or answered (409), and every field its
author wrote is served nowhere — the original title and text, an amendment's title and text,
an answer, an accept note and a reject reason all become the tombstone in the read, the
`index.json` items cache and both exports. Moderation names a message or an item line; it
does not name an individual answer, accept note or reject reason inside an item's history
(moderating the item replaces all of them).

**Rights.** The accept capability above is the right to accept. Rejecting or amending an
item needs its author or a project owner/coordinator: a viewer never posts an item in slice
1, so a viewer holding only `read` on a question must not be able to rewrite or reject
someone else's question. Answering an open question stays an ordinary member action (`read`).
The page shows Reject/Amend only to the author or an owner/coordinator; the server re-checks
the rule against a current read before the write.

**Routes.** Every POST is CSRF-protected by the existing route machinery. R7 is checked
before any role or grant check: the accept, reject, amend and answer routes take a signed-in
person and refuse every agent credential, even one holding the coordinator grant.

| Route | Body | Authority |
|---|---|---|
| `POST /v1/projects/{pid}/rooms/{rid}/items` | `{"item_kind","title","text","supersedes"?,"parent"?}` | the `rooms.post` capability (contributor/coordinator/owner) |
| `POST .../items/{seq}/accept` | `{}`, `{"note": "..."}` or `{"parent": "..."}` | requirement: `requirement_editor` -> `coordinate`, otherwise `proposals.write`; decision: `coordinate` (owner/coordinator); question: 400 |
| `POST .../items/{seq}/reject` | `{"reason": "..."}` | the item's author, or a project owner/coordinator |
| `POST .../items/{seq}/amend` | `{"title": "...", "text": "..."}` or with `"parent": "..."` for a requirement | the item's author, or a project owner/coordinator |
| `POST .../items/{seq}/answer` | `{"text": "..."}` | `read` (any member) on a question |

**Accepted items become the kit's existing records, in existing fields only.** The pointer
`orchestra:room/<room-id>#<sequence>` goes in a requirement's description, a proposal's
`evidence` list or a decision's rationale; there is no requirement `source` field and no new
record shape. A requirement editor's accept creates and accepts a requirement through the
released B1 routes and appends the pointer to that acceptance's generated native decision.
A contributor's accept submits a requirement proposal as that person. A decision item's
accept creates a native decision through the service-only canonical `room-decision` action,
which re-checks the signed-in account's live owner/coordinator membership (never a credential)
inside the endpoint under the authority lock and binds the item's stored title, text and
pointer before the guarded write; it also refuses an item in an archived room there.
Reject, amend and answer create no record.

**One record per item, written after the checks.** The HTTP route takes the project's
item-decision lock, re-reads the item, and checks its state, moderation, room and (for an
accept) the parent job before any native record is written; the room is locked only for the
append, so the endpoint's own `.coordination.lock` is never nested inside it. A room archive
takes the same item-decision lock *before* the room lock, so it cannot slip between an
accept's check and its append: the accept either finishes and is recorded, or the archive
came first and nothing is written. The record write and the item-event use an operation
identity naming the room, the item sequence and the action — never the current event count
or the client's key — so a retry reconciles on the same record. An acceptance's identity also
follows the title and text it records, and an amendment's follows the new title, text and
parent and the line it follows, so a second amendment applies (the page offers Amend on an
amended item), amending back to an earlier text applies again, and an unchanged request
replays.

**The accept intent, and who completes it.** Before any native write, the route appends an
`item-intent` line. It names the identity, what the acceptance becomes (`record_kind`:
requirement, proposal or decision, decided once from the first person's authority), the
content digest it binds and the parent job chosen. A retry by anyone completes exactly that
intent: same kind, same parent (a retry naming another parent is refused, 409).

Who may complete it is checked live. A requirement or decision intent needs a current project
owner or coordinator; a person demoted since is refused (403), never turned into a proposal. A
proposal intent is submitted as its author, so only its author finishes it.

**How a retry reconciles.** Each person writes under their own operation id, because the
endpoint journal binds an id to the principal that first used it. Requirement and room-decision
rows are bound to the person's account, not the login session, so the same person's retry after
signing in again replays its own row.

A retry reads every earlier attempt on the intent from the endpoint's operation journal, the
caller's own included. Only the request that writes the intent has no earlier attempt of its
own. A row counts only if the endpoint wrote it for that person on the room path's route:
- its principal is the person's account (a proposal's is one of their sessions);
- its route is the room route.

A row someone else wrote under the same id counts as "that attempt wrote nothing there". The SSH
path accepts caller-chosen ids, but each intent's native ids also include a random nonce that no
read or export serves, so no member can compute them in advance. The outcomes:
- An attempt that finished: its record is adopted.
- A requirement that was created but not yet accepted: the retrying editor accepts it, or adopts
  it when it is already accepted.
- An attempt recorded as refused: it wrote nothing.
- An attempt whose row is in flight, unknown or missing (committed rows are kept about a day),
  the caller's own included: uncertain. The retry is refused (409) until a coordinator cancels
  the intent.

A person's attempt is logged as an `item-intent-attempt` line immediately before their own
native write, and only then, so a refused or adopting retry logs nothing. At most five people
try one intent.

So one item becomes one native record. Two can exist only when an intent whose outcome is
unknown is cancelled and the item is then accepted afresh, and the cancel line says so
(`record_may_exist`).

**Moderation always wins, and nothing stays stuck.** While an intent is pending, an
amendment, a supersede or another decision is refused (409 `accepting`). Three things cancel
it with an `item-intent-cancel` line:
- moderation, in the same room-lock section as its tombstone;
- archiving a room, which cancels every pending intent in it first;
- an owner or coordinator, through `POST .../rooms/{rid}/items/{seq}/intent/cancel {reason}`.
  An intent's author may cancel only their own proposal-kind intent, and only while they still
  hold the proposal authority (an author demoted to viewer cannot).

Moderation and archive work out the attempts' outcomes before taking any lock. The room lock is
the project's `.coordination.lock`, which the endpoint's reads need, so they never wait on the
endpoint while holding it. Each snapshot is keyed by the intent identity and its ordered attempt
authors. Under the item and room locks they read those authors again; an exact match uses the
snapshot, while a new or changed attempt list falls back to `record_may_exist: true`.

The cancel line names the identity, the records the attempts are known to have written (from
the journal), and `record_may_exist` when an outcome is unknown, so a coordinator can find and
retire a stray record. A cancelled identity is refused for ever. The item's next acceptance
uses a fresh identity, which counts the cancels.

With no pending intent, moderation is exactly as before.

**Room operation-id namespaces.** Accept intents are found by their kind and identity, never
by a bare operation id. "Already decided" means only that an accept or reject event of that
item exists. A client `Idempotency-Key` starting with `room-` or `intent-` is refused (422) on
every room write route, messages included, so no line can occupy an identity an acceptance
needs. The web page's keys start with `web-`.

A second accept with a *fresh* client key after the item is decided is refused (409) and
writes no second record, proposal or decision. A contributor accept and an owner accept
racing each other produce exactly one record, decided by whichever took the item-decision lock
first. The client `Idempotency-Key` still guards the HTTP mutation.

**The items cache.** `index.json` gains a per-room `items` list: the current views and their
decision history. It is a cache only. `rooms.py` builds it with the same function that a
rebuild uses from the segment lines, so deleting the index or any stale byte check rebuilds
identical states; the lines stay the truth. A moderated item's title, text, parent job and
every user-written event field are dropped on moderation and on rebuild.

**Rollback.** An older kit reads the requirements, proposals and decisions created here
unchanged (the pointer rides in fields it already has). A `.385` reader, and a `.388` reader
older than this revision, does not know the `item`, `item-event`, `item-intent`,
`item-intent-attempt` and `item-intent-cancel` line kinds, so it names such a room damaged instead of serving it; a kit without rooms ignores
`.rooms` entirely. Nothing in the tracker or the coordination sidecar changes shape.

**Export.** The Markdown export adds each item with its state, evidence pointer and record,
then its item events. The JSON-lines export carries the item, item-event and intent lines,
with a moderated item's title, text, parent and every user-written event field replaced by
its tombstone (an intent's recorded parent is dropped too).

## Serving delivered bundles over HTTP

Web reviewers holding `reviews.write` or `reviews.approve` in a project can read a contribution's
delivery metadata at `GET /v1/projects/{id}/tasks/{task_id}/delivery[?contribution=ID]` and fetch
its verified git bundle at `GET /v1/projects/{id}/tasks/{task_id}/delivery/bundle[?contribution=ID]`
(or via `http_client.py delivery PROJECT TASK [--contribution ID] [--out FILE] [--verify]`; on the
SSH/host `client.py`, `client.py delivery` refuses with the fixed host-transport sentence and reads
nothing from disk).

- **`delivery_roots` in `deployment.private.json`** (list of absolute directory paths, default
  `[]`): the only directories from which `GET .../delivery/bundle` (and the verified `bytes` field
  of `GET .../delivery`) will open a recorded bundle file (for example `["/srv/orchestra-drop"]`).
  The service strips any `HOST:` prefix from the contribution's recorded `delivery.path` without
  comparing host names and resolves only the absolute path below it under a registered
  `delivery_roots` directory, opening the file with `O_NOFOLLOW` and requiring a regular file. A
  symlinked `delivery_roots` root directory refuses everything under it (`410`), and any symlinked
  parent directory or symlinked bundle file below a root is likewise refused (`410`). When a worker
  drops a bundle on another host (for example `goomba:/srv/orchestra-drop/<lane>/...` read from a
  `koopa` service), the operator copies or mounts the drop folder at the matching real directory
  path under a registered `delivery_roots` directory on the serving host; a bundle that is missing,
  outside every registered root, a directory or FIFO, or under/at a symlink answers `410`
  (`"The delivered bundle is not available on this service."`).
- **`delivery_serve_max_bytes` in `deployment.private.json`** (positive integer up to 2 GiB,
  default `268435456` = 256 MiB): maximum bundle size served over HTTP; a larger bundle answers
  `413 payload_too_large` before any byte is streamed.
- **Serve-time verification and audit:** before sending any bytes, the service checks that the
  file size does not exceed `delivery_serve_max_bytes`, verifies the git bundle header and full
  file SHA-256 against the contribution's recorded `delivery.sha256`, and runs `git bundle
  list-heads` (60 s timeout) to verify that the bundle advertises the contribution's recorded
  40-hex `commit`. Any checksum, header, or `list-heads` mismatch or timeout answers `503`
  (`"The delivered bundle does not match its recorded checksum."`) with zero bytes sent. Every
  bundle download and every post-authorization refusal records a `delivery.bundle.read` entry in
  the HTTP audit log.

### Program interfaces (slice 3a)

The canonical backend serves `GET /v1/projects/{pid}/interfaces` (paged at 50)
and `GET .../interfaces/{key}` at CAP_READ. Proposal/revision are
`POST .../interfaces`, `PATCH .../interfaces/{key}` or
`POST .../interfaces/{key}/revisions`; acceptance is
`POST .../interfaces/{key}/accept`. All writes use Idempotency-Key and the shared
record body's revision/hash/F3 conventions. See CLI_CONTRACT's **Program interface
register** for the closed fields, lifecycle distinction and pinned `iface:` syntax.
The defining area's coordinator proposes with program proposal standing; the
program coordinator accepts, with an interfaces-scoped owner delegation for agents.
For the [JJBP staging draft route](OPERATIONS.md#jjbp-staging-interface-drafts),
GET detail adds a verified `proposal_origin` for the reviewed draft. The PM
uses the same pinned accept request. Acceptance of a draft from this route
requires the staging route to be enabled, completed host-private provenance,
and an independent accepting party even when the installation's general
independence rule is off. Draft detail remains readable when staging is off.
No link adds membership or read permission. A complete readable, consumer-free view
is required to accept a state-only retirement; no override is implemented. Schemas
are pointers/digests, never automatically fetched, and compatibility reads unverified.
The deployment mutation lock precedes project locks; busy is 503, not an indefinite
wait. The isolation harness includes catalog/detail and all interface route names.

## Waiting snooze partial-write reconciliation (`503`)

`POST /v1/projects/{pid}/waiting/snooze` (and SSH `waiting snooze`) writes a
reserved `Kind: wait-snooze-v1` native audit comment and persists the matching
host journal entry under `<project>/.wait-snoozes/`. If the native audit comment
succeeds and persisting the host journal entry then fails, the route answers
`503` (`uncertain`) naming the recorded comment ID. That recorded audit comment
still counts toward the episode's renewal cap (`2` renewals per episode, unless
overridden by a non-waited-on human project owner) even though plain journal-only
waiting reads do not display the un-persisted snooze. **Retry with the same
`Idempotency-Key` (or `request_id`) and body** to reconcile the host journal
entry idempotently without writing a duplicate audit comment or spending another
renewal; abandoning a `503` attempt without retrying leaves the recorded audit
comment counted as a spent renewal. Passing `"request_id": null` in JSON is
treated as omitted so the retry identity is still derived from `Idempotency-Key`.
