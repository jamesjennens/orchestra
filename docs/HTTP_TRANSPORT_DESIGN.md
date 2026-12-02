# Office HTTP transport and project access design

**Status:** design proposal for review; not an implementation, deployment plan, or
accepted BRD baseline.

This document defines a bounded security and product boundary for an office
deployment of Orchestra. It addresses browser users and command-line workers
without weakening the existing SSH/local transport. Examples use synthetic
names and tokens. No real credentials, private project history, or office
hosting assumptions belong here.

## 1. Goals and non-goals

The design should let an ordinary user use a browser or an authenticated
client without SSH access or access to a shared home directory. It should
preserve canonical task, claim, checkpoint, history, review, lifecycle and
backup semantics. A server-side authorization decision, not a hidden UI
control, must protect every read and mutation.

The first design assumes local accounts and passwords, a future seam for an
external identity provider, a global superuser, and project memberships with
`owner`, `contributor` and `viewer` roles. It does **not** select an office
domain, SSO provider, network policy, public exposure, cloud vendor, email
service, Git permission model, or deployment topology. Those are unresolved
authority and operations decisions, not defaults to smuggle into an
implementation.

The HTTP service is an authenticated adapter to the canonical coordination
service, not a replacement for repository permissions, Git hosting, TLS
termination, operating-system isolation, or deployment approval.

## 2. Threat model and trust boundaries

### Assets

- Project names, task descriptions, comments, attachments, review evidence,
  actor attribution and audit records.
- Account password verifiers, browser sessions, worker credentials, revocation
  state, backup keys and service configuration.
- Cross-project confidentiality and mutation authority, especially membership,
  ownership and superuser administration.

### Adversaries and assumptions

The threat model includes an unauthenticated internet or office-network caller,
an authenticated user attempting cross-project access or privilege escalation,
stolen/expired browser or worker credentials, replayed requests, malicious
attachments, a compromised browser, and a buggy or misconfigured reverse proxy.
It also includes an operator accidentally exposing a database or backup.

The first deployment trusts the host operator, the canonical database process,
the TLS/reverse-proxy boundary and the configured secret store. It does not
trust client-supplied actor strings, project identifiers, role claims, hidden
frontend routes, or request ordering. A superuser is an administrative
authority, not an emergency bypass that should be shared by workers.

Compromise of the host, canonical database account, backup encryption key,
reverse proxy, or active superuser is outside the service's ability to repair;
the recovery plan must detect, revoke, rotate and restore from a known-good
copy. Denial of service and traffic analysis are deployment concerns, with
rate limits and monitoring as mitigations rather than guarantees.

### Required invariants

1. Every protected request has one server-derived authenticated principal or is rejected. Login accepts anonymous credentials under throttling; reset redemption authorizes only the account bound to a valid single-use reset token. Neither grants access to project data before authentication.
2. The effective actor/run identity is mapped from authenticated credentials;
   a submitted actor label is metadata and may never grant authority.
3. Every project-scoped read and write is authorized against current
   membership, not a stale client claim.
4. Role changes, disablement, revocation and project deletion take effect
   before the next authorized operation.
5. Audit entries do not contain passwords, bearer values, session cookies, or
   full attachment contents.
6. Errors do not reveal whether another project, user, task or identifier
   exists unless the caller is authorized to know it.

## 3. TLS and request boundary

TLS terminates at an operator-managed reverse proxy or at the service itself;
the choice is a deployment decision, but plaintext must never be accepted on a
production-facing listener. The proxy must validate its certificate chain,
redirect or reject HTTP, set a bounded request body size, preserve only the
documented forwarding headers, and send a trusted request ID. The application
must ignore client-supplied `X-Forwarded-*` values unless the connection came
from a configured proxy.

Use modern TLS defaults supplied by the maintained proxy, disable obsolete
protocols/ciphers, enable HSTS only after the HTTPS hostname is stable, and
document certificate renewal and clock requirements. Internal proxy-to-service
traffic should use a loopback or protected socket; if it crosses hosts, use
authenticated TLS or an equivalent protected channel. The service binds only
to the configured interface and never exposes the database listener.

Responses set `Cache-Control: no-store` for authenticated data and credentials.
Cookies use `Secure`, `HttpOnly`, an explicit `SameSite` policy and a narrow
path/domain. CORS is disabled unless a separately approved browser origin list
is configured; `*` is not valid for credentialed requests.

## 4. Accounts, sessions and worker credentials

### Local human accounts

Accounts have stable opaque user IDs, display names, disabled state, timestamps,
and a password verifier. Store passwords only with a current memory-hard
password hashing scheme such as Argon2id (or the selected platform equivalent)
with a documented cost policy and upgrade-on-login path. Never log or persist
the password, reset secret, session cookie or bearer token.

The first bootstrap must require an out-of-band operator action that creates
the initial superuser with a one-time password setup or equivalent. There is no
shared/default password. Login has uniform failure responses, per-account and
per-source throttling, bounded attempts, and audit events for success, failure,
disablement, reset and logout. An administrator reset invalidates existing
sessions and records the acting administrator; disabling an account preserves
historical attribution while denying new work.

Browser login creates a server-side session with a random, high-entropy opaque
identifier. Store only a hash of the identifier, principal, issued/expiry times,
last-use metadata and revocation state. Rotate the session after login and
privilege changes; expire idle and absolute lifetimes; revoke on logout,
disablement, password reset and explicit administrator action. State-changing
browser requests require a synchronizer token or a documented same-site
double-submit CSRF defense. Do not put session values in URLs or
`localStorage`.

#### Sign-in throttling and the password rule (kittrial-5bb.501)

Three counts of failed sign-ins are kept in the service's memory, each a list of failure times pruned to
its window:

| Count | Key | Limit | Window | Over the limit |
|---|---|---|---|---|
| Pair | account and source group | 10 | 5 minutes | `429` with `Retry-After` until the oldest counted failure leaves the window; on the shared source, slow mode instead: one checked attempt per 20 seconds, else `429` with `Retry-After` |
| Per account | account, from any source | 30 | 15 minutes | slow mode: one checked attempt per 20 seconds, else `429` with `Retry-After` |
| Per source | source group | 100 (300 for the shared source) | 15 minutes | slow mode: one checked attempt per 5 seconds, else `429` with `Retry-After` |

- The source group is the client address for IPv4 and the /64 for IPv6 (`address_group`), so a holder of a /64
  is one client for the pair as well as the per-source count. A sign-in whose address cannot be told apart from
  everybody else's (the SSH tunnel on 127.0.0.1, or a trusted proxy that forwarded none) is the shared source,
  with the higher limit.
- On the shared source every person is the same group, so a hard pair limit there would let anyone on the
  tunnel lock any account out by name, correct password refused (kittrial-5bb.501 r2). There an over-limit pair
  only slows: one checked attempt per 20 seconds for that account, whoever takes it, which bounds guessing one
  name from the tunnel at about 180 an hour, and the real user gets in at the next free slot (an insider who
  takes every slot can make that wait longer, never a lockout). Off the tunnel the pair limit still refuses
  outright. A co-tenant in the victim's own IPv6 /64 is the same group as the victim and can still hold the
  pair at its limit and lock that account out from that /64 for as long as they keep failing: accepted, as a
  /64 is one client everywhere else.
- Every failure feeds all three counts, including a failure from a known source. A success clears its pair
  only: it does not clear the aggregates, which would let an attacker with an account of their own reset them.
- A **known source** of an account is a source group that signed in to it successfully in the last 30 days, at
  most 4 per account, the oldest dropped first. A sign-in from a known source skips both aggregate limits and
  meets the pair limit only, so someone failing against a name elsewhere cannot lock its user out from their
  usual place. Known sources are kept in memory; after a restart everyone counts as new until their first
  success.
- **A restart resets every count**, not only the known sources: the pair, per-account and per-source failure
  counts and the slow-mode slots are in the service's memory and are not saved, so after a restart an attacker
  starts with a fresh budget. The audit log of failed sign-ins is saved and survives.
- Slow mode never refuses outright, but its wait is **not a promise of 20 or 5 seconds**: the slot is taken
  atomically under the store's lock by whoever comes first, and during an attack an attacker may take every
  slot, so a user at a new place can wait longer. A known source is not affected. A request turned away as busy
  (the gate of 16 sign-ins in flight) or refused with `429` takes no slot and counts nothing.
- Memory is bounded: each map holds at most 10,000 keys and each list at most its limit plus one. A new key at
  the cap sweeps the keys with nothing inside their window and, if the map is still full, evicts the tenth of the cap
  with the fewest recent failures. To push a target's 30 failures out of the per-account map an attacker must hold
  10,000 other names with at least 30 failures each inside 15 minutes: 300,000 failures, 333 a second, where the
  sign-in gate (one scrypt of about 47 ms at a time) lets through about 20 a second. The same holds for the pair
  map (10 each, 5 minutes: 100,000 failures, 333 a second) and the source map (100 each).
- Distributed guessing at one account, which the gate alone limited to about 10 a second, falls to 30 plus
  45 per 15 minutes, about 300 an hour.
- A change of password by its owner (`POST /v1/accounts/{id}/password` with `current_password`) is held to the
  same counts for the account and the request's source group, and a wrong current password feeds them: ten
  wrong guesses and the eleventh is `429`, and a sign-in from that source is throttled with it. A
  superuser's change without `current_password` is not throttled and counts nothing, as there is nothing to
  guess. Any password change, by the owner or a superuser, also deletes the account's pending reset values, and so
  does disabling the account; a reset value is refused for a disabled account with the usual answer.
- A sign-in for an account with no password yet runs the same scrypt check as one for a missing account, so
  response time does not tell them apart.
- **Accepted residual (review finding C):** a stored password hash made with older, cheaper scrypt parameters
  is checked at those parameters, so a failed sign-in for such an account is faster than for a missing one
  (measured 2.8 ms at n=2^10 against 47 ms) and timing can still show that the account exists. It lasts until
  that account next signs in successfully, which re-hashes the password at the current parameters.
- The source of a request behind a trusted proxy is the RIGHTMOST address of `X-Forwarded-For`, so the proxy
  must append the client's address (nginx `$proxy_add_x_forwarded_for`), not pass a client's header through.
  Behind a chain of proxies only the last hop's address would be seen.
- The installation's password minimum is 5 characters unless the operator sets another from 1 to 1024
  (`--password-min-length`). It applies when a password is set; a stored shorter password keeps working.

### Worker/API credentials

A project owner or superuser may issue a named, project-scoped worker
credential through an authorized API operation. The secret is displayed once, stored server-side
only as a verifier or token hash, and carries an ID, owner user ID, allowed
project(s), allowed operation scope, creation/last-use/expiry timestamps and
revocation state. Prefer short-lived access tokens obtained from a separately
authenticated session; if a long-lived credential is required for unattended
work, require an explicit expiry and rotation.

Bearer credentials travel only in `Authorization: Bearer ...` over TLS. Never
accept them in query strings, referers, browser bundles or logs. Revocation
checks the credential record on every request; a signed self-contained token
alone is insufficient because immediate revocation is required. A key ID may
be logged, but not the secret or a reversible token.

The credential's server-side subject determines the authenticated user. A
requested `actor` such as `worker/example-run-7` is retained only as
attribution after validation and binding to that subject and credential. It
cannot impersonate another user, authorize a role change, or escape the
credential's project/scope. Run IDs remain distinct from stable human
ownership and are not leases.

### Personal agents (kittrial-5bb.22)

An **agent** is a personal identity owned by exactly one user ("Kestrel, agent of
Priya"), not a user account and not a project role. It exists so a person can run
a local assistant (for example GitHub Copilot in VS Code) in one folder of their
own machine and pull work over the API without SSH or shared directories.

- **Registry.** `state['agents'][agent_id]` holds `id`, `name`, `owner` (user id),
  `tool` (free text), `working_directory`, optional `machine` and `notes`,
  `last_seen_at`, `enabled` and the granted `projects`.
  `working_directory` is a free-text hint for the owner's own machine; the server
  stores it, never reads or resolves it, and only the owner or a superuser
  receives it in a response. For anyone else the field is omitted and
  `working_directory_hidden` is set instead.
- **Credential.** Creating an agent returns a one-time credential built from the
  same record, token-hash, expiry, revocation and idempotent-replay machinery as
  the project worker credential, extended with `agent_id` and a project grant.
  The secret is shown once; `.orchestra/agent.json` holds the server URL, the
  agent id and the project ids and **no secret**. The secret belongs in
  a per-agent curl config file in the user profile (`%USERPROFILE%\.orchestra-agent-<name>.curlrc` on Windows, `~/.orchestra-agent-<name>.curlrc` on macOS/Linux, mode 600) holding one line `header = "Authorization: Bearer <secret>"`; every call hands curl that file with `-K`. An environment variable is only a secondary fallback, and `.orchestra/` is kept out of Git. (Owner's practical update of
  2026-09-29, superseding the "VS Code secret storage or the OS credential store
  first" wording of owner decision 9; an agent in VS Code cannot read those stores.)
  The setup snippet and the copyable resume prompt never contain the secret and
  never show it being assigned on a command line (shell history).
- **Authority.** Project access is granted like membership but is always capped at
  the owner's **current** role by the same `http_authority.decide` /
  `credential_capabilities` rule used by the .19 worker credentials, and the grant
  list itself is read live, so narrowing it takes effect on the next request. A
  grant may only name a project the **owner** can read: a non-owner request is
  refused with `404`, and a superuser editing somebody else's agent may not store a
  project outside that owner's membership either, because such a grant could only
  ever be a leak waiting to be read. A disabled agent, a revoked credential, a
  disabled owner and a removed owner membership all stop the agent on its next
  request (`401`/`403`/`404`). An agent credential can never manage agents,
  accounts or projects.
- **Attention.** Attention and the next-action list are computed at **read time**.
  Every granted project is re-authorized with the same live-authority check the task
  routes use (`Service.check_authority` with `CAP_READ`), so a project the reader can
  no longer read - the owner left it, or the grant was narrowed - is skipped rather
  than read: a stored grant is a ceiling, never a licence. Each project's tasks are
  read through one current-work snapshot per project, reused by all agents in the
  request. The endpoint backend reads one `work` command per page of `MAX_PAGE`
  rows, up to its queue bound; it adds no native task-list or owner-filtered read.
  The in-process backend reads each project once. Counts include every row read;
  claimable suggestions and final actions have separate caps. `truncated` reports
  those caps or an incomplete queue walk. My work keeps its existing short
  principal-specific queue cache and reuses it for agent cards; standalone agent
  reads stay fresh. Live authority is checked before either read. `GET /v1/agents/me` returns the
  agent record and its `claim_limit`/`raise_by` only, with no work read (kittrial-5bb.303);
  `GET /v1/agents/me/next` returns the stable JSON
  `attention`/`next_actions` contract with separate task-row and `/brief` links,
  prioritised as changes-requested, blocked, in-progress, then review work
  (review-recommended, to-review) and claimable task, then awaiting review and
  awaiting integration (see HTTP_DEPLOYMENT.md, "What an agent is told to do next").
  The order of the list is the contract, including the order of kinds that share a
  priority number.
  A claimable task suggestion is the one bounded rule (kittrial-5bb.6): the row's own
  `claimable` answer from the shared `work` predicate -- open, unassigned, no
  contribution, and not an epic, decision, gate, job, record anchor or a task carrying
  the `decision` label. Epics, decisions and jobs are therefore never offered as
  claimable work, and a delivered or held task never looks unclaimed. It is a
  suggestion, never a reservation: an atomic claim can still be refused. The queue row
  carries `claimable`, and the review-queue rows also carry `review_state` and
  `claimable` only -- no `next_actor`, `work_state` or reconciliation field travels on
  the HTTP next-actions.
  Action kind names are the contract; numeric priority values are relative sorting
  hints and may change. Other own review states still receive an action naming
  their state and who acts next, including an operator action for malformed history.
  Blocked and in-progress actions expose `newer_activity` from the current-work
  projection: external activity not incorporated by the latest checkpoint. Missing
  checkpoint or uncertain history stays unknown. The linked brief's additive
  `newer` field retains the canonical bounded summary and its coverage/omissions;
  no read incorporates activity or acknowledges a direction. This current read is
  separate from a held request or wake notification.
  A replacement contribution does not answer outstanding review items: submit
  structured responses against the current contribution as well.
  There is no scheduler, background job, poller or timer: the owner resumes the
  agent manually and re-reads the route.
- **Owner API.** Session routes `POST /v1/agents`, `GET /v1/agents`,
  `GET /v1/agents/{id}`, `PATCH /v1/agents/{id}`,
  `POST /v1/agents/{id}/disable|enable`,
  `POST /v1/agents/{id}/credentials` and
  `POST /v1/agents/{id}/credentials/{cid}/revoke` return the registry plus
  per-agent attention, the working directory and the resume prompt for the owner
  (and for a superuser). Ordinary users see only their own agents, so the path
  cannot leak. The `projects` field is the stored grant **ceiling**; the attention
  data beside it is always filtered through the reader's live authority.
- **Project-scoped agent API (owner decision 4).** A project owner or admin - the
  project's own `CAP_PROJECT_ADMIN` boundary, never `agents.manage` - may
  `GET /v1/projects/{id}/agents` to list the agents whose grant names their project,
  `GET /v1/projects/{id}/agents/{agent}` for one of them, and
  `DELETE /v1/projects/{id}/agents/{agent}` to remove the project from that agent's
  grant. The view is deliberately narrower than the owner view: `id`, `name`,
  `owner`, `owner_display_name`, `actor`, `last_seen_at` and `enabled` only, never
  `working_directory` (nor `working_directory_hidden`) and never the agent's other
  project grants. The removal is recorded in the project audit and takes effect on
  the agent's next request because `decide` re-reads the live grant: the credential
  is refused (`403`/`404`) on that project's routes and the project drops out of
  `/v1/agents/me/next`. Nothing else is revoked - the agent stays enabled, keeps its
  other projects and credentials, and its own owner keeps every other control.
- **Settled owner decisions.** The owner settled the personal-agent design choices
  on 2026-09-27 (comment `01a0e2f2-569c-7d03-94ee-36b8dd61940a`): decisions 1, 2, 3,
  5, 6, 7 and 8 keep the shape documented here (the credential may see its own
  `working_directory` and credential list; superusers see every agent and path; the
  default credential scopes are tasks/checkpoints/reviews/feedback; `/next` keeps
  its priority order; disable revokes all credentials and enable restores none; the
  registry limits and `actor = agent id` stand). Decision 4 and decision 9 (secret
  store first, environment variable only as a documented fallback) are implemented
  as described above; the checkpoint item `owner-decisions-pending` is resolved.
- **Handoff.** This service owns the JSON contract only. The browser screens
  ("Your agents" on My work, directory display, copyable resume prompt) are
  kittrial-5bb.20 and consume these responses unchanged.

### Future external authentication

Keep a provider-neutral identity binding table: local user ID, provider name,
provider subject, binding state and audit metadata. External login may map to an
existing account only through an explicit, reviewed linking or invitation
operation. Do not auto-link on an email string. The first implementation must
not pretend that SSO, MFA, recovery email or group synchronization exists.

### Provisional local lifecycle defaults

For the first implementation, use configurable defaults of a 30-minute
browser idle timeout, 12-hour absolute browser session lifetime, and session
rotation on login, password reset, disablement and privilege change. Logout
revokes the current session immediately. Password reset is an authenticated
superuser operation in the initial local deployment: it generates a
single-use random reset value returned once to the authenticated superuser over TLS with no-store headers, then delivered through the operator's approved out-of-band channel, expires it after 30 minutes, stores only its hash, and
revokes all sessions and worker credentials owned by the reset account.
There is no email dependency.

Worker credentials default to project scope, the minimum selected operation
scope, 30-day expiry and explicit owner/superuser revocation. Creation returns
the secret once; the server stores only a verifier. A future deployment may
shorten or extend these values by configuration, but expiry and revocation
checks remain mandatory. SSO and MFA can later replace or strengthen login
without changing project authorization or actor binding; neither blocks the
first local implementation.

## 5. Project isolation and authority

Projects are opaque server identifiers with a separate membership relation.
Every query, export, attachment fetch, audit read and mutation carries an
authorization filter before data retrieval. Do not use user-controlled project
paths or a global search that can disclose names, counts, existence, history or
identifiers from unauthorized projects. Storage paths are generated from
validated opaque IDs, not project names.

The minimum action matrix is:

| Operation | Superuser | Project owner | Contributor | Viewer |
| --- | --- | --- | --- | --- |
| List/open an authorized project | all | own | member | member |
| Read tasks, history, decisions, checkpoints and permitted attachments | all | own | member | member |
| Create a project (global account policy) | yes | authenticated creation policy | authenticated creation policy | authenticated creation policy |
| Invite/remove members and assign contributor/viewer | all | own | no | no |
| Assign/remove project owner | all, subject to safeguard | policy-controlled, subject to safeguard | no | no |
| Create/update jobs, tasks, feedback and checkpoints | all | own | member, per operation | no |
| Claim work as the authenticated worker subject | all | own | own permitted credential | no |
| Submit/revise a contribution or review request | all | own | member, per workflow | no |
| Issue worker credentials | all | own project | no | no |
| Revoke worker credentials | all | own project | own credential only | own credential only |
| Read project audit | all | own | no | no |
| Disable users, reset accounts, manage all projects | yes | no | no | no |

“All” is still subject to audit and destructive-operation confirmation. Project
role never grants Git merge, repository administration, deployment or host
access. The coordinator-proposed initial defaults are configurable service
policy, not owner-approved BRD text:

- Authenticated users may create private projects; the creator becomes the
 first owner. A deployment may disable self-service creation, in which case
 only a superuser creates projects and assigns the first owner.
- Owners may assign contributor/viewer membership, but only a superuser may
 assign or remove project owners. The final active project owner cannot be
 removed or disabled without an explicit superuser recovery action.
- Exactly one or more protected superusers exist. The final active superuser
 cannot be disabled, demoted or deleted through the ordinary API.
- Members may read tasks, history, decisions, checkpoints, feedback and
 ordinary permitted attachments. Viewer access excludes audit records,
 membership administration and mutations.
- Project owners and superusers may read project audit records. Private
 feedback follows project membership, not the personal “My work” filter.
- Superusers can administer every project; no cross-project search or
 identifier disclosure is implied for ordinary members.

Role assignment must be checked against the assigner's current role and cannot
accept a client-supplied role claim. These defaults may be configured before
implementation tests, but changing them requires a reviewed policy decision
and corresponding authorization tests.

## 6. Minimal API and required browser workflow

The minimal API is JSON over HTTPS and reuses existing canonical operation
semantics. It should expose only bounded operations, with stable error codes,
request IDs and pagination cursors:

```http
POST /v1/sessions
Content-Type: application/json

{"username":"alex@example.invalid","password":"<not-recorded>"}
```

```json
{"session":{"expires_at":"<timestamp>","csrf_required":true},
 "user":{"id":"usr_opaque_01","display_name":"Alex"}}
```

```http
GET /v1/projects/proj_opaque_01/tasks?limit=50&cursor=<opaque>
Authorization: Bearer <worker-secret>
```

```http
POST /v1/projects/proj_opaque_01/tasks/task_opaque_07/checkpoints
Idempotency-Key: req_01H...
Authorization: Bearer <worker-secret>
Content-Type: application/json

{"checkpoint":{ "...": "canonical checkpoint payload" }}
```

The server derives the principal and permitted project from the credential.
An optional `actor` field is checked only for the credential's registered
attribution namespace; a mismatch is rejected rather than trusted. Mutating
responses include the canonical operation ID/result, not a success-shaped
fallback after an uncertain write. Use `401` for absent/invalid credentials,
`403` for authenticated but unauthorized actions, `404` for an inaccessible
resource where existence must not leak, `409` for stale state or idempotency
conflict, `413` for bounded payload violations, `429` for throttling, and
`5xx` only for an operation whose commit status is explicitly unknown.

For a review write whose `previous` is no longer the chain head, the `409` body
carries the transport-neutral detail produced by `review_workflow.StaleReviewPrevious`
(`code` `stale-previous`, `task`, `supplied_previous`, current `latest_comment_id`,
`review_state`). It is the same object the SSH/CLI transport prints as one canonical
JSON line on stderr, so a caller can rebuild the payload without a blind extra read;
the values are identifiers and state only, so the caller must still re-read the chain
content before deciding.

The browser workflow is required product scope, not an optional GUI. It uses
the same API and server authorization for sign-in, project creation/joining,
membership administration, task briefs/current checkpoints, paginated history,
contribution/review queues, feedback and artifact links. Reading never
acknowledges work. The UI is not the security boundary, does not store
long-lived bearer secrets, and must surface stale/conflict/error states. The
follow-up web-interface task owns visual design, accessibility and the
end-to-end browser walkthrough; this document fixes its security and API
contract.

### Bounded route and operation contract

The following is the first bounded surface. “Backend mapping” means the
existing canonical operation whose authorization wrapper must run before the
call; it does not authorize direct database access. Protected mutation rows require the authenticated principal, applicable current membership check, and a request ID. Login is anonymous; reset redemption uses the validated token ID and bound account as its limited authority. These exceptions cannot perform other account or project mutations.

| Route/operation | Principal and role | Preconditions | Idempotency and response/errors | Backend mapping |
| --- | --- | --- | --- | --- |
| `POST /v1/accounts`, `GET /v1/accounts` | Superuser; list is superuser-only | Create requires unique username and initial disabled/unset password; list is administrative | Create key scoped to principal + route (not payload); `201` account without a password, `403/409`; list `200` redacts secrets | Account create/list and audit |
| `POST /v1/sessions`, `DELETE /v1/sessions/current` | Anonymous login; authenticated logout | Login uses local account; logout uses current session | Login is not idempotent; `201` session or uniform `401`; logout exact session returns `204` | Local account verifier; session create/revoke |
| `GET /v1/service/certificate` | Anonymous, no log-in; only an https service started with `--cert` has the route at all | The loaded TLS context must present a certificate: the route asks that very context with one in-memory handshake (`ssl.MemoryBIO`, no socket, after `load_cert_chain`); plain HTTP, the first-install tunnel, and a context the handshake cannot be made against have no route | Keyless read; `200` `{"certificate", "sha256"}` where the certificate is the certificate the handshake presents first, PEM-encoded by the kit (never the key, never an echo of the file; the `--cert` file is not read a second time and nothing is decoded, so there is no size or per-block cap); `404` otherwise; `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` | The loaded TLS context's own certificate; no canonical mapping (kittrial-5bb.203, review 01a12488) |
| `POST /v1/accounts/{id}/password`, `POST /v1/accounts/{id}/reset`, `POST /v1/accounts/reset/redeem`, legacy `POST /v1/accounts/{id}/reset/redeem`, `POST /v1/accounts/{id}/disable` | Password change: account owner or superuser; reset issue/disable: superuser; reset redeem: reset recipient | Change requires current password or superuser; issue creates a pending single-use reset; body-route redeem requires the token account's login name or exact ID, an unexpired reset value and new password; legacy redeem remains exact-ID-only | Change key scoped to principal + account + operation; redeem key scoped to verified reset token ID + account + route; reset issue key scoped to admin + account; `204/200`, `401/403/409/429`; reset issue returns the value once to the authenticated superuser; redact logs and use no-store. A lost response retries to metadata only; explicitly invalidate the pending token and reissue with a new key. Reset redemption is scoped to token ID + account + route, with request hash checked separately. Wrong reset codes feed the same account/source slowdown counts as sign-in. If a login name collides with another account's ID, both accounts are throttled before token examination and failures feed both counts; the token match never chooses the bucket. Each 401 refusal has one audit entry | Password verifier update; reset-token consume; account disable and session/token revocation |
| `POST /v1/projects`, `GET /v1/projects`, `POST /v1/projects/{id}/archive` | Authenticated user; create default enabled; list members only; archive owner/superuser | Create validates unique metadata; archive requires active owner or superuser and confirmation | Create/archive key scoped to principal + project (when present) + route; `201/200`, `403/409` | Project create/list and archive state transition |
| `PUT /v1/projects/{id}/members/{user}`, `DELETE .../members/{user}` | Owner or superuser | Assigner is current owner or superuser; only superuser may assign/remove owner role under default policy; cannot remove final active owner | Key scoped to principal + project + operation route + target; `200/204`, `403/409` | Membership add/remove and role transition |
| `POST /v1/projects/{id}/worker-credentials`, `POST .../worker-credentials/{credential}/revoke` | Owner or superuser issues; owner of credential may revoke own | Project membership current; requested scope subset of issuer scope | Issue key scoped to principal + project + route; request hash detects payload conflicts; `201` secret once, exact uncertain retry `200` metadata only; revoke key scoped to principal + project + credential, `204`; `403/409` | Credential registry and revocation |
| `POST /v1/agents`, `GET /v1/agents`, `GET /v1/agents/{agent}`, `PATCH /v1/agents/{agent}`, `POST /v1/agents/{agent}/disable`, `POST /v1/agents/{agent}/enable`, `POST /v1/agents/{agent}/credentials`, `POST .../credentials/{credential}/revoke` | Authenticated session; the owning user or a superuser per agent | Agent name/fields bounded; a project grant must name a project the **agent's owner** can open (a superuser may not grant a project outside the owner's membership); a disabled agent cannot receive a credential | Personal routes are session-only (an agent or worker credential gets `403`); create/issue key scoped to principal + route; `201` secret once or `200` metadata-only exact retry; `403/404/409`; `working_directory` is returned only to the owner/superuser; attention is filtered per project through `decide` with `CAP_READ` and each project is read once per request | Personal agent registry and credential records (no canonical mapping) |
| `GET /v1/agents/me`, `GET /v1/agents/me/next` | Agent credential only | The credential is live, the agent is enabled and the owner is a current member; for `/next`, each granted project is re-checked with `decide` (`CAP_READ`) before its tasks are read | Read-only, no idempotency key; `GET /v1/agents/me` answers from the agent record only (identity, `claim_limit`, `raise_by`, the caller's own credential expiry) and makes **no work read**; `GET /v1/agents/me/next` computes attention/next-action from one bounded current-work snapshot per project and carries the counted `limit`/`held`/`available` view; counts, claimable and action bounds report `truncated`; `401/403/404` (kittrial-5bb.303) | Live registry plus, on `/next` only, one canonical `work` command per page, capped by the owner's current role |
| `GET /v1/projects/{id}/agents`, `GET /v1/projects/{id}/agents/{agent}`, `DELETE /v1/projects/{id}/agents/{agent}` | Project owner/admin (the project's `CAP_PROJECT_ADMIN`), never `agents.manage`; a non-member gets `404` and an agent/worker credential `403` | A grant may only name a project the **agent's owner** can open; the delete requires the project to be in that agent's live grant | Reads are keyless; the delete is a project mutation keyed to principal + project + route + agent and records `agents.project.revoke` in the project audit; `200`, `403/404`; the response is the narrow safe view with no `working_directory` | Live agent registry (grant narrowing); no canonical mapping |
| `POST /v1/projects/{id}/jobs`, `PATCH /v1/projects/{id}/jobs/{job}`, `POST /v1/projects/{id}/tasks`, `PATCH /v1/projects/{id}/tasks/{task}` | Owner/contributor for create/update according to project policy; viewer denied | Membership current; update carries resource version; task parent/job must be in same project | Key scoped to principal + project + route + client operation ID; `201/200`, `403/409` | Canonical job/task create/update |
| `GET /v1/projects/{id}/tasks`, `GET .../tasks/{task}` | Project member; viewer may read | Membership checked before query and cursor validation | Opaque cursor bound to principal/project/query; `200`, `401/403/404` | Canonical task/list/show and history views |
| `POST /v1/projects/{id}/tasks/{task}/claim` | Contributor/owner or bound worker credential | Task open/claimable and actor binding matches credential. A refusal on a task that is not closed answers with at most ten `detail.candidates` (`{task,title}`) from the one bounded claimable rule, never the refused task, plus `detail.candidates_truncated` and `detail.candidates_notice` when the list was cut; the fall-through queue read is made unless the task is closed, so a CLOSED task carries no candidates and costs no read — not even a closed task that still has an assignee, which reports `held_by` and is answered without the extra read or a candidate list (kittrial-5bb.6 review item 2c). Advisory: a candidate is not a reservation and the next claim is still atomic | Key scoped to principal + project + task + route; `200`, `403/409` | Existing atomic claim operation |
| `POST /v1/projects/{id}/tasks/{task}/reviews` | Contributor submits; project owner requests or approves; a member or agent with the `reviews` capability who is not the author records `recommend` (advice, never an approval; see REVIEWS.md) | Current contribution and review chain are read under same authorization check | Key scoped to principal + project + task + route; `201`, `403/409` | Structured contribution/review protocol |
| `POST /v1/projects/{id}/tasks/{task}/checkpoints` | Contributor/owner; viewer denied | Checkpoint previous/cursor is current; task membership remains valid | Key scoped to principal + project + task + route; `201`, `403/409` | Canonical checkpoint append |
| `GET /v1/projects/{id}/tasks/{task}/history` | Project member; audit is separate | Cursor is bound to authorized task/project snapshot | Opaque cursor; `200`, `403/404/409` | Bounded history/activity read |
| `POST /v1/projects/{id}/feedback`, `GET /v1/projects/{id}/feedback` | Contributor/owner may add; project member may read per default policy | Source task/version and evidence are bounded; membership current | Add key scoped to principal + project + route; `201`; list cursor; `403/409` | Feedback append/list stream |
| `GET /v1/projects/{id}/setup` | Owner or superuser (project administration), session only; contributors, viewers and credentials `403` | Membership checked before the read | Keyless read of the setup steps; the host steps come from the read-only `setup-status` endpoint action and carry no guidance or onboarding text (kittrial-5bb.118) |
| `GET /v1/projects/{id}/coordination` | Anyone who may read the project (`CAP_READ`), credentials included | Membership checked before the read | Read only: who coordinates, the rules, and the host's operator list through the web-service-only `host-coordination` action, sent without an authority block (kittrial-5bb.198) |
| `POST /v1/projects` with `"create": true` | A superuser, or an account a superuser granted "may create projects", within its limit; session only; never a credential | The grant and limit are re-checked in the endpoint under the authority lock; the project is registered only after the host reports it created | Key scoped to principal + route; `201`; `403` uniform without the grant; `409` name not available, nothing made, or an incomplete creation that names the project |
| `PUT`/`DELETE /v1/accounts/{id}/project-grant` | Superuser, session only | `{"limit": 1..100}` (default 5) | Audited as `accounts.project-grant` |
| `GET /v1/project-creations` | Superuser, session only | Read-only: creations that stopped half way, with the operator commands | Keyless read |
| `GET`/`PUT`/`DELETE /v1/projects/{id}/onboarding` | Owner or superuser, session only | Plain text, at most 8000 bytes with the kit's first line; guidance is not settable | Audited as `projects.onboarding` with the size |
| `PATCH /v1/projects/{id}` | Owner or superuser, session only | Exactly `{"repository": value}`; shape-checked, no password, at most 300 characters | Idempotent; audited as `projects.repository` without the value; `null` clears it |
| `GET /v1/projects/{id}/members` | Project member (any role), superuser, the project's own worker credential; a non-member gets `404` | Membership checked before the read | Keyless read; cursor bound to principal/project/query; `200`, `401/404/409/422`; account `disabled`/`superuser` flags only for project administrators | Membership relation (public account fields only) |
| `GET /v1/projects/{id}/worker-credentials` | Owner or superuser (project administration); contributors, viewers and credentials `403`, non-members `404` | Membership checked before the read | Keyless read; cursor as above; metadata only, never the secret or its hash; agent credentials are listed on the agent routes | Credential registry |
| `GET /v1/projects/{id}/tasks/{task}/brief` (additive: `activity_cursor`, `checkpoint_template`, `newer`; see HTTP_DEPLOYMENT "What an agent needs to write a checkpoint") | Project member; viewer may read | Membership checked before the canonical read | Keyless read; `200`, `401/404`; reading acknowledges nothing; canonical newer summary retains bounded refs, omitted counts and unknown/windowed coverage | Canonical `bd show` + `brief --json` (checkpoint, review projection, lifecycle, dependencies, newer activity) |
| `GET /v1/projects/{id}/queue` | Project member; viewer may read (every row is already visible in the task list) | Membership checked before the canonical read | Keyless read; optional `state`; cursor as above; `complete: false` when the bounded canonical walk stopped early | Canonical `work` queue |
| `GET /v1/me/work` | Browser/session principal only; credentials `403` | Walks the caller's own memberships (bounded), re-authorizing each project live; `to_review` only where the caller holds approval; `agent_prompts` (one per agent the caller owns) tailored by the caller's live capabilities per project, never containing a secret | Keyless read; `truncated` and `unavailable` report partial reads | Canonical `work` queue per project, personal agent registry |
| `GET /v1/accounts/lookup?username=&project=` | Session principal with project administration on `project` | Exact, case-insensitive username; missing, partial and disabled accounts give one `404`; at most 20 lookups per principal per 10 minutes | Keyless read; `200` `{id, username, display_name}`, `403/404/422/429`; each authorized lookup is audited on the project with a digest of the name | Account registry |

Every route uses the section 7 idempotency rule: payload fields, contribution IDs, previous versions, claim context and other preconditions are part of the canonical request hash, not extra key namespaces. For example, retrying project creation with the same principal, route and key but a different project name returns 409, not a second project. A contributor issuing credentials is denied; a project owner promoting another owner is denied under the selected default, even though ordinary membership edits are permitted. Authenticated account policy governs project creation independently of roles on existing projects. Self-revocation only reduces authority and cannot issue credentials.

All successful mutation responses contain the canonical operation or record
identifier and committed state. `401` means no valid authenticated principal,
`403` means the principal lacks authority, `404` hides inaccessible existence,
`409` covers stale state, final-admin safeguards and idempotency conflicts,
`413` covers limits, `422` covers invalid structured payloads, and `429`
covers throttling. A timeout or `5xx` never fabricates success: the client
must reconcile with the same idempotency key or canonical read.

Membership and revocation race handling is transactional at the service
boundary: authorization reads the account/session/credential, membership,
role and resource version under one database transaction or equivalent
serializable check; the mutation records the checked authorization version.
Revocation/disablement commits invalidate future operations and waits for
in-flight transactions to commit or abort before reporting completion. A
request that loses the race returns `401`, `403` or `409` and cannot complete
the canonical mutation.

Existing actor-owned claims are mapped by an explicit migration table from
legacy actor string to stable user ID and, where applicable, credential ID.
The first authenticated operation must prove possession of the mapped
credential; spelling, display name, SSH key comment and actor string alone are
not proof. Ambiguous or unmapped claims remain attributed historical records
and require an explicit owner-authorized handoff before a new principal acts.

## 7. Attachments, replay and idempotency

Request bodies, individual attachments, total request size, count, filename
length, decompressed size and accepted media types are bounded at the proxy
and application layers. Store attachments outside source control under
server-generated names, bind metadata to the authorized project/task, compute
content hashes while streaming, and reject traversal, symlinks, ambiguous
encodings and archive bombs. Download authorization is checked independently;
the original filename is display metadata only.

**Current build status (rev3).** The `.19` service validates attachment bounds,
filenames and media types, but no route persists attachment content yet: the artifact
binding is deferred with the job/artifact routes. A syntactically valid attachment is
therefore rejected with `501 not_implemented` rather than accepted and dropped. The
service never returns `201` while discarding submitted evidence.

An exact retry of a canonical mutation sent no more than 29 days after the original attempt (the journal's `JOURNAL_RETRY_HORIZON_SECONDS`) is never re-executed, as long as the total uncredited forward clock error (forward steps of 24 h or less that were not real elapsed time) stays below 24 h; recover with `--reset-high-water` after correcting the clock. An older retry is unsupported. A service-local route's exact-retry window is the 24 h HTTP idempotency record, kept on the same confirmed timeline.

Every mutation that can be retried accepts an idempotency key scoped to
authenticated principal, project and operation route. The key namespace does
not include the request payload: store the canonical request hash separately,
canonical result or explicit in-progress/unknown state, expiry and audit
pointer under a uniqueness constraint; the same key with different content returns a conflict. A repeated exact
request returns the original canonical
result; it must not duplicate a task, comment, attachment registration or
role change. Idempotency does not make a non-transactional external side effect
exactly once, so the response and reconciliation protocol must expose unknown
outcomes.

**Current build status (rev3).** Reservation, mutation and receipt are atomic for
in-process mutations, and every canonical mutation carries a deterministic operation
identity that the endpoint journals durably with the effect. A retry after a lost
response replays the recorded canonical envelope instead of repeating the effect; an
authority change persisted first is observed by the endpoint immediately before the
effect under the same cross-process lock. Attachments excepted, see above.

**Current build status (rev4).** The authority and identity boundary is now expressed
in server-side configuration rather than request data:

* *Authority location.* The live-authority document and its lock are passed to
  `endpoint.py` as launch arguments (`--authority-store`, `--authority-lock`) by the
  trusted HTTP service, exactly like `--root`. `store`/`lock` fields inside a request
  body are ignored even when the configuration is present, and without a
  configuration the whole `authority` block is ignored (the SSH compatibility path
  has no HTTP principal to check). `--require-authority` marks the trusted mutation
  launch, so a mutation that omits the descriptor is refused with `126` instead of
  silently skipping the live check. An SSH-shaped request that supplies hostile
  `authority.store`/`authority.lock` therefore cannot read a chosen server file or
  create a lock at a chosen path.
* *Identity.* `operation_hash` binds the authenticated principal, the actor label,
  the route, the project, the action arguments and the attachments. A client-supplied
  `operation_id` reused by a *different* principal is a clean conflict (`2`), never a
  replay of another principal's committed envelope; an exact retry by the same
  principal still replays.
* *Exceptions.* An express `PreEffectFailure`, or a validation/refusal exception
  (`ValueError`/`KeyError`/`TypeError`/`IndexError`/`UnicodeError`) raised before the
  effect's first native write, releases the reservation and reports the real error at
  `rc=2`. Any other exception (a `subprocess` timeout, an `OSError`, a mid-flow error
  after a write) keeps the reservation and reports `124` uncertainty, because the
  write may already have committed. The pre-write test is the instrumented
  `NativeRunner` injected into the effect (`endpoint.py`): it is the effect's only
  route to `bin/bd`, records whether a mutating invocation was attempted, and treats
  an unrecognized verb as a write.
* *Journal store.* The live journal is `<PROJECT>/.http-operations.sqlite3`, a SQLite
  database (stdlib `sqlite3`) with one indexed row per identity and one transaction per
  `reserve`/`complete`/`lookup`. The pre-revision-7 `operation_id -> envelope` JSON
  document is imported once on first open and renamed `.http-operations.json.migrated`
  (kept for audit). A row is an entry (`in_progress`/`committed`/`unknown`) or a
  tombstone (`state='expired'`); a commit or a reclaim is one small write instead of a
  whole-document re-serialisation, so keyed latency no longer grows with the journal.
* *Journal bounds.* Retention is **by time only**. A committed receipt is never
  compacted, deleted or otherwise evicted while its own replay window is open, whatever
  the store's size; the byte budget (`MAX_JOURNAL_BYTES`, entries plus tombstones) and
  the compact tombstone count (`JOURNAL_TOMBSTONE_LIMIT`) are reported by
  `OperationJournal.stats()` and `admin.py journal`, never enforced by eviction, and
  accumulated tombstones never block a write. `MAX_ENVELOPE_BYTES` still bounds one
  retained envelope: an oversized response is recorded by digest and a retry reports
  uncertainty instead of returning a truncated result. Reclaim never drops a record: it
  compacts a genuinely closed window to a tombstone that still refuses an exact retry,
  and a tombstone is removed only by age (`JOURNAL_TOMBSTONE_SECONDS`) against the
  trusted clock. The single admission bound is the live-identity count
  (`JOURNAL_LIMIT`); when the store genuinely cannot hold one more live identity the
  mutation fails closed with `124`, rolls back, and the pre-existing store is untouched.
* *Journal maintenance.* The store runs in WAL mode, keeps
  `live_count`/`tombstone_count`/`total_bytes` running totals in `meta` (updated in the
  same transaction as every row write, so admission and the reported size never scan the
  table), and records the directed `actor`, the canonical `route` and the precomputed
  `replay_until`/`expires_at` per row. Replay-versus-expired is decided with the
  trusted clock (see rev9 below); rows are stamped with the raw clock.
* *Service record store.* The HTTP service's idempotency receipts and committed
  canonical results live in `<state>.records.sqlite3` (`http_auth.RecordStore`, WAL,
  time-only retention) rather than inside `http.json`, so the state document no longer
  grows with the number of keyed operations and no keyed operation rewrites it.
* *Affected non-HTTP callers.* `endpoint.py` is also the SSH worker entry. Every SSH
  request that carries an `operation_id`, and every `brief`/`history`/`checkpoint`
  request that passes through the guarded branch, uses the same journal and the same
  bounds; SSH does **not** run the live-authority check (there is no HTTP principal)
  and cannot opt into or out of it from request data. `InProcessBackend` (disposable
  local validation) keeps its own receipt store and is unaffected.

**Current build status (rev5).** Revision 5 answers the three round-5 review requests
at the same boundary:

* *Pre-effect validation.* Refusals raised by the guarded effects (`work`/`review`/
  `handoff`/`lifecycle`/`coordinate`/`brief`/`history`/`checkpoint`) before any native
  write keep `rc=2` and their real message instead of being flattened to a generic
  `124`, and the operation identity is released so an identical retry re-executes
  rather than returning `124` forever. Over HTTP this restores the `400 invalid`
  response for, for example, approve-without-contribution. A failure after a write is
  unchanged: the identity stays held and the caller sees `124`.
* *Journal retention.* Retention is split by state. A committed receipt is replayable
  for `JOURNAL_COMMITTED_RETENTION_SECONDS` (default 1 day): inside that window an
  exact retry replays its recorded envelope. An uncertain reservation
  (`in_progress`/`unknown`) is the only long-lived record and stays live for
  `JOURNAL_RETENTION_SECONDS` (default 7 days); it is never evicted while its window
  is open and an exact retry reports uncertainty. When a window closes the record is
  compacted to a *tombstone* (operation id + request hash + principal), so an exact
  retry after reclaim is refused as expired with `rc=2` rather than re-executed.
  A persisted, non-decreasing `high_water` mark plus a skew allowance
  (`JOURNAL_MAX_SKEW_SECONDS`) stops reclaim from dropping a live identity when the
  wall clock jumps implausibly far forward. The receipt windows are the documented
  limit of the idempotency guarantee; `admin.py journal --prune-before EPOCH` is the
  only action that removes a record without a tombstone, so it is the only one that
  can let an exact retry repeat.
* *Operator tooling.* `admin.py journal PROJECT [--retention SECONDS]
  [--committed-retention SECONDS] [--reclaim-expired] [--reset-high-water]
  [--prune-before EPOCH]` inspects the journal in place (entries, tombstones, per-state
  counts, expired/reclaimable count, retained bytes, file bytes, clock-skew flag) and is
  the explicit recovery path: `--reclaim-expired` compacts closed windows into
  tombstones, `--reset-high-water` accepts the current clock as the high-water mark
  after a genuine clock correction, and `--prune-before EPOCH` hard-removes a still-live
  identity after the operator has reconciled canonical state. All run under the project
  coordination lock.
* *Principal binding.* A request's `authority` descriptor binds the operation identity
  only when the endpoint was launched with a live-authority store. On the
  unauthenticated SSH path the descriptor is caller-controlled and is ignored, so an
  SSH request cannot assert another principal's identity for the journal.

**Current build status (rev7).** Revision 7 answers the three round-6 review requests at
the same boundary:

* *Byte pressure never loses an identity.* The previous `_fit()` dropped the oldest
  tombstones - including still-live ones - to get the document under `MAX_JOURNAL_BYTES`,
  so under 60 KB envelopes the identity it had just compacted was dropped on the next
  write and an exact retry re-executed the effect. A tombstone is now removed only by
  age against the trusted clock; the byte budget is met by compacting a terminal receipt
  (which shrinks the store and adds the protecting tombstone) or by retaining the digest
  instead of an oversized body; and when the bounds cannot be met the mutation fails
  closed with `124`, rolled back, pre-existing store intact, no effect attempted. The
  count bound behaves the same way: reclaim stops at it and leaves the remaining closed
  records in place, where they still refuse an exact retry.
* *Journal throughput.* The whole-document JSON journal (re-serialised several times per
  operation under the coordination lock, 619 ms median at the 20k-ops/7-day steady
  state) is replaced by the indexed SQLite store, with one transaction per keyed
  operation and the same public API, retention semantics and idempotency invariants. The
  legacy document is imported once and kept as `.http-operations.json.migrated`.
* *Skew guard.* `high_water` no longer ratchets toward a jumped-forward clock: while the
  clock is more than `JOURNAL_MAX_SKEW_SECONDS` ahead of the mark the mark is left
  unchanged, so reclaim and compaction stay refused. `admin.py journal
  --reset-high-water` is the explicit operator recovery for a genuine correction, after
  which reclaim compacts closed windows to tombstones as usual.

**Current build status (rev8).** Revision 8 answers the seven round-7 review requests at
the same boundary:

* *Byte budget no longer evicts in-window receipts.* `_compact()` tombstoned the oldest
  committed row whenever the store exceeded `MAX_JOURNAL_BYTES`, with no replay-window
  check, and tombstones counted toward the same budget; 60 KB envelopes collapsed the
  effective replay window to about 2.2 h, and at saturation 41k tombstones made every
  keyed op `124` after about 32 s of compaction under the project lock. Retention is now
  by time only: `_fit()` reclaims only genuinely closed windows, the byte and tombstone
  budgets are reported (`stats()['over_bytes']`, `over_tombstones`) instead of enforced,
  tombstones never block a write, and the only refusal is the live-identity bound
  failing closed with `124`, rolled back, no effect attempted.
* *Crash-atomic legacy migration.* The schema, the legacy-document import and the
  `legacy_migrated` marker commit in ONE transaction, and the marker is checked on every
  open, so a crash between schema creation and the import leaves the legacy JSON intact
  and the next open completes the import instead of ignoring the file.
* *Journal backup/restore.* `admin.py backup` takes a consistent
  `sqlite3.Connection.backup()` snapshot of the project journal under the backup lock and
  `restore-new` restores it, so the store really is included in a native project backup
  (`bd backup` covers Dolt only).
* *The state document no longer holds keyed records.* HTTP results and idempotency
  receipts moved into a SQLite record store with time-only retention.
* *Flat latency.* WAL plus `meta` running totals remove the per-operation full-table
  scans; the journal rows also carry the directed actor, route, `replay_until` and
  `expires_at`.
* *Trusted clock on the read path.* `expired()` uses the same trusted clock as a write,
  so during a +8 day jump a 60 s-old committed receipt replays and a live uncertain
  reservation reports `124`; a skewed write is clamped so it can never store a future
  `at`. (Superseded by the rev9 trusted clock below.)

**Current build status (rev9).** Revision 9 answers the round-8 review:

* *Idle gaps no longer freeze the clock.* Rev8 advanced `high_water` only while the
  clock was within 24 h of it, so an ordinary weekend froze the trusted clock for good
  (no reclaim, rows stamped with the old mark, refusals from day 1.4 at a scaled limit).
  Each store (journal and `RecordStore`) now persists `high_water` (largest raw clock
  seen by a write), `suspect`, `anchor` and `suspect_since`. A step of more than
  `JOURNAL_MAX_SKEW_SECONDS` (24 h) makes the store suspect (the first step records
  `anchor = high_water`); once the raw clock has run for
  `JOURNAL_SUSPECT_SETTLE_SECONDS` (1 h) after the step the next write clears it. While
  suspect the trusted clock is `min(now, anchor + 24 h)` (rev10: anchor plus the time
  elapsed since the step, capped at 24 h) and reclaim/tombstone deletion
  do not run; otherwise it is `now`. Rows are stamped with the raw clock. After a
  weekend the first hour is suspect and then normal operation resumes with no
  operator. A forward jump is held for an hour; a jump that persists longer is
  accepted (in-window receipts may then become refused tombstones; never
  re-executed). A refused (`JournalFull`) write still commits its clock observation
  and time-based maintenance, so a full journal can settle and reclaim.
* *Flat latency at 30-day steady state.* Schema 5 adds a `(state, reclaimed_at)` index
  so tombstone ageing is a range scan over stale tombstones only, and the column
  backfills run once in the schema-upgrade transaction instead of on every open.
* *The tombstone count never gates reclaim.* `JOURNAL_TOMBSTONE_LIMIT` is advisory
  (`over_tombstones`); closed receipts are always compacted, so they never count
  toward `JOURNAL_LIMIT`.
* *restore-new validates first.* The journal snapshot is opened read-only and checked
  (`PRAGMA quick_check`, required tables) before any project, Dolt restore or
  coordination file is created.
* *Route on HTTP rows.* The HTTP service sends the route with a keyed mutation, so the
  journal row records it (and the operation hash binds it).

**Current build status (rev10).** Revision 10 answers the round-9 review:

* *An accepted jump can no longer age a tombstone out.* Rev9 aged tombstones on the raw
  clock, so a +8 day jump that settled after the hour deleted tombstones still inside
  their real 30-day horizon and a 25.8-day-old identity re-executed. Schema 6 persists
  `jump_credit` (the non-decreasing total of every suspect forward step, added when the
  step is observed) and a per-tombstone `aged_from = reclaimed_at - jump_credit`; a
  tombstone is deleted only when `aged_from < now - jump_credit - horizon`, using the
  `(state, aged_from)` index. `--reset-high-water` never reduces the credit. Receipt
  reclaim still uses the raw clock once not suspect (worst case `rc=2`).
* *Client retry contract.* A step of 24 h or less is not suspect and not credited, so an
  exact retry must be no older than `JOURNAL_RETRY_HORIZON_SECONDS` (29 days); inside it
  a retry is never re-executed while the total uncredited forward clock error stays
  below 24 h (rev11 wording), and an older one is unsupported.
* *Trusted clock during a jump.* While suspect the trusted clock is
  `clamp(anchor + (now - suspect_since), anchor, anchor + 24 h)`, counting only time
  elapsed since the step, so a 60-second-old receipt replays during a jump.
* *Snapshots* are converted to `journal_mode=DELETE`, leaving no `-wal`/`-shm` in
  `backups/`.

**Current build status (rev11).** Revision 11 answers the round-10 review:

* *HTTP idempotency records on the confirmed timeline.* `RecordStore` deleted records
  with `expires_at <= raw now` once suspicion cleared, so after an accepted +8 day jump
  and a correction an exact retry of `credentials.issue` 10 minutes after the original
  issued a second credential. Each record now stores
  `expires_confirmed = expires_at - jump_credit` (its own mirrored clock state and
  credit, schema 2, upgraded atomically with credit 0) and is expired or deleted only
  when `expires_confirmed < now - jump_credit`; rewriting a reservation keeps its
  original confirmed expiry.
* *Contract wording.* The retry guarantee holds while the total uncredited forward clock
  error stays below 24 h; steps of 24 h or less compose (three false +23 h steps
  re-execute retries about 28.4-29.1 days old). No dense-write crediting was added.


Credential issuance is the deliberate exception to replaying a secret. The
issuance idempotency record stores the credential ID, request hash, status and
secret-delivery state, but never the bearer secret. If the `201` response is
lost, an exact retry returns `200` with the credential ID and
`secret_available:false`; it never creates a second secret and never exposes
the original secret after the one-time delivery window. The caller then uses
`POST .../worker-credentials/{id}/revoke` with the same authenticated owner
or superuser, reconciles the revoked state, and issues a new credential with a
new idempotency key. A failed or uncertain issuance is therefore explicitly
reconciled, not treated as a usable credential. Reset issuance uses the same metadata-only uncertain-retry convention: the superuser reissues a reset with a new key, atomically invalidating the previous pending reset before returning a new value once. An exact successful redemption retry reconciles the recorded result without changing the password again; a consumed token cannot authorize new content or another operation. Revoke has its own idempotency
record and returns `204` for the committed revoked state; it does not replay
or return an issuance secret.

Pagination cursors are opaque, bounded and bound to principal/project/query
scope. Do not accept client offsets as authorization or use timestamps alone
where stable tie handling is required. Rate-limit login, token creation,
attachment upload, exports and expensive history queries separately.

## 8. Audit and privacy

Append audit events for login outcomes, session/token issuance and revocation,
account/role/project changes, authorization failures, attachment operations,
canonical mutations, idempotency reuse/conflict, backup/restore and operator
recovery. Each event includes server time, request ID, authenticated user ID
or anonymous result, credential ID where safe, project/resource IDs only when
authorized, action, outcome and a redacted reason. Actor/run attribution is
additional metadata, never the identity field.

Audit storage is append-only to ordinary service callers, access-controlled,
retained under an explicit policy, and included in protected backup scope.
Define redaction, export and incident-review procedures. Do not log request
bodies, Authorization headers, cookies, passwords, reset values, CSRF values,
attachment contents or raw query strings containing secrets.

## 9. Deployment, backup, recovery and SSH compatibility

The service runs under a dedicated least-privilege account with a private
runtime root, separate secret/config paths, a loopback or protected service
socket, resource limits and health/readiness checks that do not disclose
credentials. The deployment package must document reverse-proxy setup,
certificate renewal, secret provisioning, clock synchronization, log
retention, upgrades, rollback and shutdown. Public listeners are not enabled
by this design task.

Backups contain the canonical native database plus coordination sidecar,
authentication/session/token revocation state, project membership, audit data
and the private onboarding/configuration material required for recovery.
Encrypt off-machine copies, restrict key access, define retention, and never
copy live credentials into source. A restore drill uses a new isolated
deployment, verifies hashes, revocation state, memberships, audit continuity
and pending operations, then performs an explicit cutover. Rotate all
deployment secrets and invalidate sessions/tokens if compromise is suspected.

SSH remains a supported explicit transport for operators and migrations. It
continues to use the existing actor/configuration contract and does not gain
HTTP roles implicitly. Local same-host transport remains explicit and does not
fall back to HTTP or SSH. During migration, do not expose the database or
shared runtime path to ordinary browser users.

### Implementation contract versus rollout configuration

The `.19` implementation may proceed against a disposable local configuration
once the route matrix, defaults above, transaction/revocation rules and
contract tests are reviewed. It must use placeholders for hostname,
certificate paths, proxy address, secret-store location, retention and
recovery owner. Those are office rollout configuration, not prerequisites for
implementing or testing the service.

The office deployment owner later selects the real hostname, certificate
operator, network exposure, backup key owner, retention period, recovery
objective and incident contacts. A future SSO provider and MFA policy are
integration choices; they are not prerequisites for the first local
username/password implementation. The service must retain an identity-provider
seam and be explicit when an office rollout has not selected one.

## 10. Phased migration and exit criteria

1. **Design and contract review:** review this boundary, route matrix,
   configurable defaults, threat model and test plan. Keep the current
   trusted SSH deployment unchanged. Exit when the coordinator records review
   disposition and the implementation briefs reference this design.
2. **`.19` disposable service:** implement the minimal API/auth package behind
   a private TLS test endpoint using synthetic local configuration. Exit when
   contract tests demonstrate local login/logout/reset/disable, project
   isolation, actor binding, revocation races, idempotent retries, bounded
   attachments, audit redaction, restart and restore; no office listener is
   required.
3. **`.20` required browser workflow:** build sign-in, create/join, project
   membership, task/claim, checkpoint/history, feedback and contribution/review
   screens against the reviewed API. Exit when a fresh synthetic user and
   second worker complete the browser walkthrough, unauthorized project data
   stays hidden, stale/retry errors are visible, and accessibility checks pass.
4. **Pilot bridge:** create explicit local accounts and project memberships.
   Register worker credentials per project and map existing SSH actor/run
   records to stable user IDs as attribution metadata. Do not infer identity
   from actor spelling or silently merge people. Exit when one disposable
   project cohort passes backup/restore and rollback, with SSH still available
   for operators.
5. **Office rollout:** the deployment owner selects hostname, TLS, proxy,
   secret store, retention, recovery and optional external authentication.
   Run a backup/restore drill, invite users, monitor audit/rate-limit signals,
   and migrate one approved cohort at a time. Exit only after explicit
   operational approval and live verification; this design grants neither.

No migration step changes the draft BRD in place. Requirement changes,
authority decisions and implementation acceptance are separate canonical
records; previous snapshots and SSH evidence remain reproducible.

## 11. Test and review strategy

Tests should be disposable and synthetic:

- Unit tests for password-hash policy, session/token expiry and revocation,
  role/action decisions, actor binding, project filters, error redaction and
  canonical idempotency keys.
- HTTP contract tests for unauthenticated access, cross-project reads/writes,
  role escalation, final-owner/superuser safeguards, CSRF/cookie behavior,
  stale cursors, replay, conflicting idempotency keys, pagination and clean
  JSON errors.
- Fuzz/property tests for paths, filenames, JSON limits, Unicode, compressed
  attachments and malformed forwarding/auth headers.
- Disposable integration tests for two projects and multiple accounts,
  concurrent claim/comment/review operations, uncertain responses followed by
  exact retries, credential revocation, restart and backup/restore.
- TLS/proxy checks for plaintext rejection, forwarding-header trust, secure
  cookies, cache controls, body limits and request-ID propagation.
- Browser acceptance tests, in the later UI task, for create/join, membership,
  task/review/checkpoint flows, keyboard navigation and no data leakage.
- Personal-agent contract tests (implemented in `tests/test_http_agents.py`) for
  one-time credential setup with a secretless `.orchestra/agent.json`, the
  `me`/`next` REST contract, read-time attention after a changes-requested
  review, working-directory privacy, role/scope caps, cross-project denial,
  revocation, agent disable, owner disable and owner-membership removal, and the
  absence of any scheduler or poller.
- Operational review of secret provisioning, log redaction, restore cutover,
  rollback and incident credential rotation. No live office service is a
  valid test fixture.

Review must separately label design acceptance, implementation, tests,
integration, deployment and live verification. This document claims none of
those lifecycle facts merely because examples or proposed tests exist.

## 12. Open decisions before implementation and rollout

The following are genuine coordinator/owner decisions, with the recommended
default already usable for disposable implementation:

- **Project creation:** recommend authenticated creation with creator as owner;
  effect of disabling it is that only a superuser can create and assign the
  first owner.
- **Owner delegation:** recommend only superusers assign/remove owners; effect
  is that project owners administer contributor/viewer membership only.
- **Visibility:** recommend members read private feedback and permitted
  attachments, while only owners/superusers read audit; effect is narrower
  disclosure for viewers and contributors.
- **Recovery authority:** recommend superuser-only local reset with the
  provisional 30-minute reset value and immediate credential/session
  revocation; effect is an operator-controlled, no-email bootstrap.
- **Office rollout:** select the hostname, TLS termination/certificate
  operator, proxy trust and network exposure; effect is deployment-specific
  configuration, not a change to the API contract.
- **Operations:** assign deployment and backup-key owners, retention and
  recovery objectives; effect is required before office rollout/live
  verification, not before disposable implementation.
- **External identity:** select whether and when to bind an SSO provider or
  MFA; effect is a future authentication enhancement, not a prerequisite for
  local accounts.

The first implementation is blocked only on review of this contract and its
configurable defaults. `.19` and `.20` must not claim deployment authority;
office configuration, SSO/MFA and live verification remain separate decisions.

The required fresh-user walkthrough is therefore concrete: a superuser creates
an account and the user sets a password through the one-time reset redemption;
the authenticated user creates a project when creation is enabled (otherwise
the superuser creates it and assigns membership); the owner adds a second
member, creates a job and task, and issues a project-scoped worker credential;
the worker claims the task, appends a checkpoint and submits a contribution;
the owner reviews it and both users can read the permitted history and
feedback. Every transition is backed by the routes above, current role checks,
and canonical backend records. A password reset issuance alone does not
complete onboarding: only redemption by the recipient changes the verifier.
