# Owner facts and decisions

The owner ledger holds short, dated facts and decisions attributed to a person. Open **Owner page** for your own current statements, history and drafts. In a project you coordinate, open **Owner facts** to read the curated register through that project. Search matches text case-insensitively. A routing link appears only when your current authority also permits the named project.

## Steward setup

A service administrator checks the real owner and steward account IDs, the source project, and the approval for that pairing. Provision the steward only for the approved subject and project. The account must be an active coordinator or owner of that project. Keep the approval and canonical identity-to-account mapping with the operator's change record. The service records the exact pairing, administrator, timestamp and grant event in the owner ledger. Use `enabled: false` with the same IDs to revoke the grant. To change steward, revoke first and then provision the approved replacement. An old safety review expires when its grant is revoked.

```json
{
  "project_id": "program",
  "subject_id": "acct_EXAMPLE_OWNER",
  "steward_id": "acct_EXAMPLE_STEWARD",
  "enabled": true
}
```

```sh
python3 http_client.py owner-facts provision --file steward.json
```

A local web session uses the signed-in account. An agent can read the curated register or capture a draft while its effective coordinator grant and underlying project role hold. The person or steward acts via their own session for publication. Migration is done by the named steward's session.

A bound SSH coordinator can read through its own active project after the operator records an independent owner-facts enrollment and enables the private listener with `http_service.py --host-notes`. The enrollment is for the project and principal of the confined launcher. Provision with the installation's documented operator configuration.

```sh
python3 admin.py --root RUNTIME host-notes enroll research --scope owner-facts \
  --principal lane:research-coordinator --actor OPERATOR \
  --approved-by person:owner --approval decision:APPROVAL
python3 client.py --config CONFIG --project research --actor ACTOR -- \
  coordinator owner-facts list --q venue --json
```

## Capture, review and publish

Capture the owner's words, condensed to one line, on the day they state them. Include a stated date, `fact` or `decision`, and up to five project/task links. Keep office codes, client data, credential material and personal matters out of the request and its file. Links are structured task references with no URLs. Before checking a draft, the steward reads the exact text and routing. Check for incidental disclosures as well as recognizable strings.

```json
{
  "subject_id": "acct_EXAMPLE_OWNER",
  "type": "decision",
  "stated_on": "2026-12-03",
  "statement": "Use Tuesdays for the synthetic venue briefing.",
  "links": [{"project_id": "research", "task_id": "research-123"}]
}
```

- `owner-facts record --project PROGRAM --file draft.json --idempotency-key KEY` returns the draft ID and revision. `owner-facts get --project PROGRAM --id ID` shows the reviewed fields to the subject, recorder or eligible steward.
- The steward can publish with `owner-facts publish --project PROGRAM --id ID --file publish.json --idempotency-key KEY`. The file contains `expected_revision` and `safety_confirmed: true`. To let the subject publish separately, the steward performs `safety-review` with those fields. The subject then sends `publish` with `expected_revision`.
- To supersede a current row, capture its successor draft and invoke `supersede` on the old ID. Send `expected_revision`, `successor_id`, `successor_revision` and a short safe `reason`. The steward supplies `safety_confirmed: true` or reviews the draft first. The successor becomes current in the same transaction.
- Withdraw a published statement with `withdraw`, `expected_revision`, and a short safe `reason`. Its text and links disappear from the list, history and search. Protected SQLite history and older backups can still hold the previous content. If the mistaken publication contained excluded data, have the operator handle the protected copies and incident follow-up.
- Keep action keys unique. After a lost reply, send the exact request with the same key while authorized. For a stale revision, reread the record before making another decision.

Use `owner-facts list --project PROJECT` for the curated list and `owner-facts mine` for the signed-in subject's list. Both support `--status`, `--type`, `--q`, `--limit` and a continuation cursor. The curated route is `GET /v1/projects/P/owner-facts`. Its schema is `owner-facts-v1` and its item kind is `owner-statement-v1`. Read projections are bounded to 50 records and 64 KiB per request. The curated read needs no project link to the register's origin.

### Lookup reader contract

Unified project lookup (`POST /v1/projects/P/lookup` and confined `client.py lookup`) uses a separate bounded lookup reader (`OwnerFacts.lookup_read` / `OwnerFacts.host_lookup_read`) rather than the 50-record / 64 KiB per-request list projection above, which remains unchanged for its own callers. The lookup reader is bounded by three named constants in `owner_ledger.py`: a row cap (`MAX_LOOKUP_ROWS` = 20,000), an aggregate byte cap (`MAX_LOOKUP_BYTES` = 8 MiB), and a wall-time cap (`MAX_LOOKUP_SECONDS` = 5.0 s). It enforces the same audience, steward, link-redaction and draft rules as the Phase A read contract (callers never receive any row they could not read through that contract, and drafts are never returned to non-stewards or through lookup), and reports `status: "partial"` with the corresponding limit issue (`owner-row-limit`, `owner-byte-limit`, `owner-time-limit`) whenever a cap stops the scan. Owner-facts lookup is local-install-only by construction: it reads only this installation's local bound ledger path, with no remote or cross-install source.

## Tasks for you

From **My work**, open the owner to-do card. **Tasks for you** groups open items by
Now, Next office visit and No rush. The owner can save one line as an answer.
An overdue item stays open until someone acts. Its default describes the
suggested outcome. The answer moves to **Archive** and an addressed reply goes to
the original raiser's inbox. A recipient can mark the reply seen. A designated
steward can reassign a reply if its recipient loses access. The new recipient
gets the answer in their inbox. Reassignment leaves access to the original
question governed by the to-do's existing audience.

Coordinators use their active source project to raise a to-do for an eligible
owner. Send a JSON file with `subject_id`, `horizon`, `title`, `reason` and
`default_text`. Valid horizons are `now`, `next-office-visit` and `no-rush`.
Optional `due_at` takes an ISO date and time with a timezone, such as
`2026-12-18T17:00:00-05:00`. Optional `links` follows the statement format.
The same content exclusions apply to prompts and answers.

```sh
python3 http_client.py owner-todo add --project research --file todo.json --idempotency-key KEY
python3 http_client.py owner-todo list
python3 http_client.py owner-todo list --status archive
python3 http_client.py owner-todo inbox
```

Use `owner-todo get --project PROJECT --id ID` for the latest revision.
For `answer`, supply `expected_revision` and `answer` in the request file.
For `close`, `cancel` or `reopen`, supply `expected_revision` and a short
`reason`. The signed-in subject, the current named steward or the original
raiser with current web coordination access can reopen an archived item
without an answer. For `promote`, supply `expected_revision`, `type` and the
condensed `statement` plus any intended `links`. The subject must still be
eligible for an owner to-do. Promotion creates a private draft linked to the
answer. Use the statement safety review and publication steps above to publish it.
`reassign` takes `expected_revision`, `recipient_kind` (`account` or `agent`),
`recipient_id` and `reason`. Every effect with a request file requires its own
operation key. `owner-todo seen --project PROJECT --id REPLY_ID` acknowledges one
addressed reply.

For a confined SSH coordinator, use `host-notes enroll` with
`--scope owner-todos` and the project, principal and approval options above.
Use `coordinator owner-todos add --file todo.json --request-id KEY`,
`coordinator owner-todos inbox` and `coordinator owner-todos seen REPLY_ID`.
`coordinator owner-todos wait` returns an initial fingerprint and unread
pointers. Pass it as `--since FINGERPRINT --timeout SECONDS` to wait up to
50 seconds. An SSH actor session rotation keeps the exact project-principal
recipient. Web agents receive address-scoped pointers on their existing wait
route and read the reply from `/v1/me/notes`.

## Import a reviewed legacy register

Have the steward prepare a reviewed, sanitized manifest on the installation that owns the source register. Use the approved export for the register being migrated. Keep the original register and the approved artifact until totals and selected routes have been checked. Use consistent opaque source row IDs across reruns. Review all text and reasons for excluded material. Limit each batch to 200 rows and include any new successors referenced in it. A later batch may refer to a successor already imported from the same register for the same owner.

```json
{
  "dry_run": true,
  "manifest": {
    "schema_version": 1,
    "source_task": "program-example",
    "subject_id": "acct_EXAMPLE_OWNER",
    "rows": [
      {
        "source_row": "row-001",
        "type": "fact",
        "stated_on": "2026-12-01",
        "statement": "The synthetic venue opens on Tuesdays.",
        "status": "current"
      }
    ]
  }
}
```

1. Run `owner-facts import --project program --file dry-run.json` as the steward. It validates row shape and successor references and reports `created`, `existing` and the canonical JSON manifest SHA256 without printing statement text.
2. Reconcile the count against the reviewed export. Preserve the manifest object exactly, set `dry_run` false, and add `manifest_sha256` from the dry run and `safety_confirmed: true`. Apply with `owner-facts import --project program --file apply.json --idempotency-key KEY`.
3. Re-run the dry run to verify every source row already exists. Compare selected records and routes under the steward session and an unrelated authorized coordinator. A changed digest for an existing source row stops the whole batch. Make later corrections to that record through the statement lifecycle. Historical superseded rows need `superseded_by` and a short safe `reason`. A withdrawn row needs a reason and omits the old statement and links.
4. Back up the HTTP state with its SQLite record sidecar using the documented service backup. Restore both files from the same backup. The owner ledger checks their shared instance ID on every read and write and requires a regular sidecar file. For records from an unbound pre-release ledger, transfer a reviewed export into a newly initialized owner ledger.

Use the local owner ledger for new statements after cutover. During the home installation pilot, the PM relays approved statements by hand according to the rollout decision.

## Recover an interrupted initialization

After a failed first provision or draft, correct the underlying storage problem and retry the authorized request. Reuse the original idempotency key for a draft. Initialization can resume with the pending instance ID whether the schema transaction rolled back or committed before promotion.

If the ledger still returns 503, stop the service and keep protected copies of the current HTTP state and SQLite sidecar. For a missing or mismatched bound sidecar, restore the state and sidecar from the same documented service backup. Restart and check the ledger with an authorized read. Keep both current copies for recovery of any changes made after the backup.

An earlier pre-release build could write a bound ID before creating any owner tables. If service records confirm the very first initialization failed and inspection of the matching sidecar confirms it has no owner tables or owner metadata, restore a paired backup from before that initialization and retry. If the sidecar is missing, contains owner data, or its history is uncertain, preserve the files and recover from a verified matching backup before retrying. Leave the binding markers intact during diagnosis.
