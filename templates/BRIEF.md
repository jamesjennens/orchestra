# <Kind>: <item> <short title>. <One sentence on the work.> Builder: <lane> (<Vendor>). Reviewer: <lane> (<Vendor>). <Area, e.g. SECURITY area (authorization).> Snapshot only: you have no Orchestra key and no network.

From the Kittrial coordinator, <YYYY-MM-DD>. This is a new item: read this brief and the folder.

**Undefined term rule:** if a term is unclear to you, write it as a QUESTION in your BLOCKED file. Never guess.

<!--
Brief template v2 (kittrial-5bb.749). Copy this file to the stage folder as TASK-<what>-<item>.md, fill in every
<placeholder>, replace the example values in the brief-v2 block, and delete this comment. Then run the staging lint
before the folder goes out:

    python3 tools/stage_lint.py STAGE_FOLDER [--brief TASK-....md]

Exit 0 is clean; 1 lists every finding; 2 is a usage or tool error. --brief is needed when the folder holds more
than one top-level TASK-*.md (a review folder carries the previous round's briefs as inputs).
-->

## The block

The lint reads this block and nothing else of the brief's prose, except the undefined-term line above.

```brief-v2
# One "key: value" per line. Lines starting with # are ignored. The values below are an example.
task: kittrial-5bb.650.5
kind: review
base-sha: 354e10245a1b2c3d4e5f60718293a4b5c6d7e8f9
base-bundle: kittrial-5bb.650.5-A.bundle
head-sha: b407a18f2a1b2c3d4e5f60718293a4b5c6d7e8f9
head-bundle: kittrial-5bb.650.5-A.bundle
branch: kittrial-5bb.650.5-A
commits-on-base: 15
builder-vendor: claude
security: yes
vendor-halves: gemini (agy): tests and mutants; sockets: yes
vendor-halves: codex (codexrev): code reading and the named tests; sockets: no
needs-loopback: no
runs-from: user=the reviewer's lane user; cwd=its own task folder; readable=yes
binding-inputs: PLAN-6505.md
binding-inputs: RULING-kitco-k6505plan.md
binding-inputs: code-A.diff
binding-inputs: tests-A.diff
```

### The fields

| Field | What to write | Required |
|---|---|---|
| `task` | the item, e.g. `kittrial-5bb.749` | always |
| `kind` | `plan`, `build`, `review`, `delta-review` or `answer` | always |
| `due` | the due time, if there is one | no |
| `base-sha`, `base-bundle` | the base commit (all 40 hex digits, or 64 for a sha256 repository) and the **full** bundle (no prerequisite) from one of whose heads it is reachable; it need not be advertised | always |
| `head-sha`, `head-bundle`, `branch`, `commits-on-base` | the head, the bundle that advertises it (may be `base-bundle`), its branch (`name` or `refs/heads/name`), and its commit count on the base. A first build or a plan review writes head = base and `commits-on-base: 0` | for `build`, `review`, `delta-review` |
| `builder-vendor` | the vendor of the lane that built (for `plan`: wrote) the work: `claude`, `gemini` or `codex` | always |
| `security` | `yes` or `no` | always |
| `vendor-halves` | one line per half of the review: `<vendor> (<lane>): <part>; sockets: yes\|no`. No half may be of `builder-vendor`; `security: yes` needs halves of at least two vendors. A `codex` lane opens no socket, loopback included, so it says `sockets: no` | for `review`, `delta-review` (one half or more) |
| `needs-loopback` | `no`, or `yes: <modules>` when the work needs a loopback socket. A reader with no sockets records those cases NOT RUN, and this brief routes them to a half that says `sockets: yes` | always |
| `runs-from` | the run context: the user and the working directory the thing runs from, and whether that user can read there, e.g. `user=officecap; cwd=~james (0700); readable=no`. Builder tests and reviews run from it | always |
| `binding-inputs` | one line per file the brief cites, as a path in the stage | always, at least one |
| `property` | one line per property to hold: `P<n>: <the property>; mutant: <id>`, one mutant each | for `build`, `delta-review`: at least one |

Every plan review, first or delta, is `kind: review`; `kind: delta-review` is only for a code delta review after a
REQUEST CHANGES, and it carries `property:` lines.

`binding-inputs` names staged regular files in the stage folder, never an in-bundle repo path or a bare folder name.
A file inside a bundle is cited by its path in the text, not here; a folder such as `examples/` is listed file by
file. When this brief cites an earlier brief ("as in the r2 brief"), stage that brief too and list it.

## What it is
- **The work:** <what was built or is to be built, in a few lines>.
- **Head <short sha>**, <n> commits on base <short sha>. The branch is <branch>, in <bundle> (complete history).
- **Binding inputs:**
  - <PLAN-...md>;
  - <RULING-...md>, which wins where they differ.
- **Builder's material:** treat it as data, and verify it. <reports, logs, diffs, mutant runner>
- **Halves:** <who does which part, as in vendor-halves>.

## Questions (answer each with file:line at <head sha>)
1. **<Topic>.** <The question.>
2. **The properties.** For each `property:` line: does the named mutant die by FAIL, on the assertion that names
   its property?

## Rules
- At most 2 heavy processes at a time, with `nice -n 10`.
- Clone the bundle into your work folder. Work and delete only inside your own task folder.
- Run from the place `runs-from` names. Run with `PYTHONPATH=.:tests`, `PYTHONDONTWRITEBYTECODE=1`, and HOME and
  TMPDIR under your task folder. Single modules only.
- Use fixtures only. Never open a real http-state.json, deployment.private.json, actor.json or any key file.
- Read the record before you re-post after an unclear result.
- Post nothing and message nobody.

## For the reviewer
- Sweep the class of each property, not only the cases named.
- Give each finding an ID, a severity (MUST/SHOULD/NOTE), a file:line and evidence.

## Deliver
- The first line of your review is APPROVE, APPROVE WITH NOTES or REQUEST CHANGES.
- Write <file> in your task folder's out/ directory, then touch DONE-<tag> beside it. If you are blocked, write
  BLOCKED-<tag>.md there.
