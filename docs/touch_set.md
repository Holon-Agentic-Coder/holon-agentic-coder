# Planner touch set

The planner declares the files a plan expects to change in a `## Touch Set` section of the plan file. Stage 2 records
the parsed set on the plan row, Stage 3 admits the plan only when that set overlaps no flow in flight, Stage 3 then
enforces it on the execution diff, and Stage 5 calibration scores it. The parsing, matching and scoring rules live in
`sandbox_executor/touch_set.py` and the admission overlap rule in `sandbox_executor/touch_set_overlap.py`; discovery in
`flow/in_flight.py` (other worktrees' checkpoints read by `flow/worktree_checkpoints.py`), the base-branch file listing
in `flow/base_files.py`, the admission decision in `flow/admission_decision.py` (the oldest-waiter rule in
`flow/admission_order.py`), the lock and the recorded state in `flow/admission_lock.py` and `flow/admission_state.py`,
the Stage 3 hook in `flow/admission.py` and enforcement in `flow/stages/touch_set_guard.py`.

## Plan row `touch_set`

`parse_touch_set_section` parses the section of the committed plan file. The field is a list of objects, each with
`path` (a repository-relative POSIX path, a directory ending in `/`, or a glob where `*` stays within one path segment
and `**` spans directories) and, only when the plan named some, `symbols` (stored and reported, never scored). Metadata
paths (`plans/`, `executions/`, `holon-knowledge/`, `.holon/`) are never listed. Placeholder items such as `- none` are
skipped (a section holding only placeholders records `[]`), and a plan without the section records `null`; neither fails
the plan. A folder or wildcard entry prints one advisory warning naming it (at Stage 3 it matches every existing file
below it, so module paths are preferred); the entry is still recorded and the plan never fails. Example:

```json
{
  "touch_set": [
    { "path": "apps/sandbox-executor/src/sandbox_executor/touch_set.py" },
    { "path": "apps/sandbox-executor/src/sandbox_executor/calibration.py", "symbols": ["generate_calibration"] },
    { "path": "docs/" }
  ]
}
```

## `ACT-CAL` `touch_set_accuracy`

New `ACT-CAL` rows append `touch_set_accuracy` after `created_at`, the same object as the calibration report's
`touch_set`:

- `precision`: declared entries that matched at least one changed file, over declared entries.
- `recall`: changed non-metadata files covered by some entry, over changed non-metadata files.
- `unpredicted_paths` and `unused_entries`: the changed files outside the touch set and the declared entries the diff
  did not touch.

`precision` or `recall` is `null` when its denominator is zero or the plan row has no touch set (the report then shows
`n/a`).

## Stage 3 admission

Before Stage 3 snapshots branches or dispatches the executor (after the plan budget and sub-intent depth checks), the
flow reads the active plan row's `touch_set` and compares it with every flow in flight:

- **Remote view:** every admission check (a dry run too) first runs `git fetch --prune origin` in the target worktree
  through the injected git runner, inside the admission lock except in a dry run, which takes no lock. A failed or
  timed-out fetch refuses admission with its reason (fail closed). After the fetch, the branches under
  `refs/remotes/origin/` are the remote view; a listing that fails refuses too.
- **Candidates:** an open pull request whose head is a flow execution branch (`I-.../P-.../E-.../_`, one
  `gh pr list --state open` call; more than 50 open flow pull requests outside this lineage, or more than 1000 open pull
  requests in all, make discovery unavailable), and a checkpoint (`.holon/flow/checkpoint-*.json`) in another git
  worktree of the repository whose current stage is execute or review, whose plan branch still exists and whose
  admission state is not `blocked` (see [Admission state](#admission-state)). Flows of the same root intent (this run's
  own lineage) are excluded, and a local flow that also has a pull request is listed once. Discovery runs host-side; it
  only fetches `origin` and reads refs and checkpoint files, and never checks out or writes another flow's branch.
- **In flight:** a local branch or worktree alone never blocks. A candidate counts only when its flow ref is in the
  remote view:
  - an open pull request, when its head branch is still on origin;
  - a local flow, when its flow ref (the execution branch its checkpoint records, otherwise its plan branch, since a
    flow whose executor still runs has recorded no execution branch yet) is on origin, a live runner holds its worktree
    (a running process whose command line names the worktree path, or a live holder of the worktree's flow run lock),
    and the pull request of its recorded execution branch (`gh pr list --state all --head <branch>`), if any, is not
    merged or closed. A merged flow whose execution branch was deleted on origin therefore stops blocking at the next
    admission, even while its local branches, worktree and checkpoint remain. A process listing that cannot be read, or
    a failed pull-request lookup, refuses (fail closed).
- **Compared:** on concrete files, against the files of the base branch (the intent's `target_branch`, `main` by
  default, origin tracking ref first, listed once per admission with `git ls-tree -r --name-only`, metadata dropped). An
  open pull request is compared by its real changed files only (the paths of its `gh pr diff <n>` patch, a rename's
  source and a deleted file included), never by its planned touch set; a local flow, and an older waiter, by its
  declared touch set. A literal entry names itself, whether it exists or not; a folder or glob entry names only the base
  files it matches. So a changed file that exists on the base overlaps when one of this plan's entries matches it, a new
  file (absent from the base) overlaps only an identical literal path in the other set, and folder or glob entries on
  both sides meet only on existing files. A glob written for new files (`tests/test_new_*.py`) therefore overlaps
  nothing. A path with only a bracket class, such as `app/[id]/page.tsx`, reads as a literal and also as a class against
  the base. Metadata never conflicts. A base listing that fails (an unresolved branch or a `git` failure) refuses
  admission (fail closed); with no flow in flight and no waiter the base is not listed at all.
- **Refusal:** Stage 3 fails before any dispatch with a message naming each pull request and branch (or local branch and
  worktree) and the concrete overlapping files (never the folder or glob pattern), for example
  `Stage 3 refused: the touch set overlaps pull request #7 (branch I-.../E-.../_) on src/app.py; finish or merge that flow first, or rerun with --allow-overlap.`
  At most 20 files are named per flow, followed by `and N more`. The payload carries `admission_refused: true`,
  `dispatched: false` and `conflicts` (each with its full file list). A plan row without a touch set, and a `gh` or
  `git` failure during discovery or the base listing, are refused too (fail closed), with the reason in
  `admission_reason`. A dry run only logs the decision. Refusal never closes, merges or edits the other flow.
- **Blocker provenance:** every overlap refusal (a dry run and an `--allow-overlap` admission too) logs one line per
  blocker with the ref it was found by, where it was found and its pull request, for example
  `Stage 3 admission: blocker pull request #7 (branch I-.../E-.../_): ref I-.../E-.../_ found on the remote (origin); pull request #7 OPEN.`
  An older waiter is found only as a checkpoint in a local worktree and is logged as `found locally`. The payload, the
  override row and the checkpoint `admission` object keep their shape.

A checkpoint left at execute or review by an abandoned admitted run counts as in flight only while its flow ref is on
origin and a runner still holds its worktree; delete the remote branch, stop the runner or use the override. A blocked
checkpoint never counts as in flight. Local flows are compared by their declared sets only, so a local flow without a
pull request whose plan row records no touch set never conflicts, and the new files of a local flow are compared only
when one set declares them literally (a known gap: its files are not known until it opens a pull request). A resumed
Stage 3 (`--from-stage execute` or a `--checkpoint` resume) is admitted again like a fresh one, so a flow that started
since can refuse it, and each admitted resume under `--allow-overlap` appends another override row.

## Admission state

Outside a dry run, admission holds an exclusive lock on `<git-common-dir>/holon-admission.lock` (the git directory every
worktree of the repository shares, from `git rev-parse --git-common-dir`) from discovery until it has written its
outcome into this flow's checkpoint, so two overlapping flows on the same host are never admitted together. The wait is
bounded (120 seconds); a timeout refuses fail-closed with the reason, and the kernel releases the lock of a process that
dies. Flows on different hosts are not serialised; once one opens a pull request, the other's admission sees it.

The outcome is the top-level `admission` object of the checkpoint JSON (`.holon/flow/checkpoint-<slug>.json`, also kept
under `context.admission`). It is the machine-readable interface for operators: a waiting runner reads
`admission.blocked_by` to know exactly which pull requests or flows to watch before it re-runs the flow.

- **`blocked`:** a refusal for a touch-set overlap records
  `{"state": "blocked", "blocked_since": "<UTC timestamp>", "blocked_by": [...]}`. `blocked_since` is kept from the
  first refusal across retries; `blocked_by` is replaced on each refusal. Each entry names its kind, its reference and
  the overlapping files: `{"kind": "pull_request", "number", "branch", "files"}` for an open pull request (`branch` is
  its head) or `{"kind": "local_flow", "plan_branch", "worktree", "files"}` for a flow in another worktree. A refusal
  without an overlap (no touch set, discovery or lock unavailable) records nothing.
- **`admitted`:** an admission records `{"state": "admitted"}`; an `--allow-overlap` admission records
  `{"state": "admitted", "override": true, "override_conflicts": [...]}` (the `{flow, files}` conflicts it overrode, as
  in the `admission_override` row). If that row cannot be written the run is refused and the previous state is put back.
  An admission that follows a refusal also carries `waited_since` (the refusal's `blocked_since`, kept across resumes)
  and, once Stage 3 has merged the target branch into the plan branch, `refreshed_to` (the target commit merged in) and
  `refreshed_branch` (the plan branch it was merged into):
  `{"state": "admitted", "waited_since": "<UTC timestamp>", "refreshed_to": "<sha>", "refreshed_branch": "<plan>"}`. A
  refresh is due while the current plan branch is not `refreshed_branch` ([plan_refresh.md](plan_refresh.md)). An
  admission on the first check records neither field.
- **No field:** a checkpoint written before the admission state existed loads with no `admission` object and keeps the
  older rule (at execute or review it counts as in flight). So does a flow never admitted whose refusal recorded nothing
  (no overlap) or whose failed override write restored no field: until it re-runs admission or leaves execute, other
  flows' discovery counts it as in flight, which can only refuse more (fail closed), never admit an overlap.

A blocked flow is not in flight: it blocks no other flow, so two refused flows that overlap no longer list each other
forever. Every `blocked_by` entry therefore names an open pull request, an admitted (or older) local flow, or an older
waiting flow, never a newer waiter, and no cycle can form.

**Oldest waiter first.** When the lock holder finds no overlap, it still defers to another blocked flow whose declared
touch set overlaps its own on concrete files (the same base-file rule), whose `(blocked_since, plan_branch)` is older
than its own (a flow never refused counts as blocked now) and whose own `blocked_by` entries have all cleared (no longer
an open pull request; a local flow neither in flight nor waiting). It then records itself blocked by that flow as a
`local_flow` entry, and the refusal names "an older waiting flow on branch ... (worktree ..., blocked since ...)". So
when a pull request merges and every flow waiting on it re-checks, the one blocked longest is admitted first and the
others wait for it. A waiter's entry naming the checking flow itself is clear (an admitted flow, resuming, defers to no
waiter); one naming another pull request or flow of the checking flow's own lineage is never clear. An abandoned waiter
whose blockers have cleared holds newer overlapping flows back until its plan branch is deleted (which drops its
checkpoint from discovery) or a flow is run with `--allow-overlap`.

## `--allow-overlap`

`holon flow --allow-overlap` admits a refused plan anyway (child intents inherit the flag) and appends one
`admission_override` row to `executions.jsonl` on the plan branch before dispatch, recording the conflicts or the reason
(the other `executions.jsonl` readers skip it, since they filter on `entry_type`). If that row cannot be written the run
is refused, so every overlapping execution is on record (the execution branch inherits the row). Fields:

- `entry_type` and `kind`: both `"admission_override"`.
- `plan_id`, `plan_branch` and `intent_id` (the intent branch): the admitted plan. No `execution_id`.
- `conflicts`: a list of `{flow, files}`, where `flow` names the pull request and head branch (or the local branch and
  worktree) and `files` the concrete overlapping files; empty when the refusal had no conflict.
- `reason`: the refusal reason without a conflict (no touch set, discovery unavailable), otherwise `null`.
- `recorded_by`: `"flow"`; `created_at`: an ISO 8601 UTC timestamp.

## `--supersedes`

A flow re-cut after a halted first attempt has a new root intent, so the first attempt's open pull request still counts
as a flow in flight on the same files and Stage 3 refuses the re-cut. `holon flow --supersedes N` (repeatable) names the
open flow pull requests the re-cut replaces. Stage 3 drops only those pull requests from the blockers; every other open
pull request and every local flow (including a still-running local copy of the old attempt) is compared as before.
Numbers are positive integers, stored in the checkpoint as `superseded_pull_requests`, added to on a resume (never
removed) and inherited by child intents.

Each admission check logs one line per exempted pull request:
`Stage 3 admission: pull request #N is superseded by this flow (--supersedes); its overlap is ignored.` A named number
that matches no open flow pull request is logged as
`Stage 3 admission: --supersedes #N matches no open flow pull request; nothing exempted.` and neither admits nor refuses
anything by itself; the line is not logged when discovery or the base listing failed. A refusal payload lists the
exempted numbers under `superseded_pull_requests`.

Unlike `--allow-overlap`, nothing is written to `executions.jsonl` or any other ledger. Closing the superseded pull
request remains the operator's job.

## Enforcement after Stage 3

When the executor succeeds with a non-empty diff, every changed non-metadata file must match some declared entry. Files
outside the set fail Stage 3 with `touch_set_violation`: a superseding summary row in the shape of the empty-diff guard
row (see `docs/ledger_schema.md`: same `execution_id`, higher `ledger_revision`, `status: "failed"`,
`failure_reason: "touch_set_violation"`, a `summary` naming the files) is appended to the execution branch (kept for the
human), the Stage 3 payload carries `touch_set_violation` (the files), `replan_requested: true`, `container_status` and
`superseding_row_recorded`, and the engine returns to Stage 2 with transient feedback asking the planner to widen the
touch set to the listed files or decompose the plan. This shares the `MAX_REPLAN_ATTEMPTS` counter with the over-budget
re-plan; once spent, Stage 3 fails with a message naming the files. The next Stage 3 runs admission again before
dispatching. A plan admitted by `--allow-overlap` without a touch set has nothing to enforce.

## Scope widening

A flow whose intent scope misses a file the change proves it needs continues on its existing intent branch, plan,
execution branch and pull request. The engine widens to the file and records it; it never asks for a new intent. Three
guards apply one rule, and each of them checks the excluded lists before it widens.

### Excluded paths are refused

An intent excludes a path by listing it under `out_of_scope` or `reserved`. An entry is a file, a directory ending in
`/` or a pattern, matched like a touch-set entry. No stage widens to an excluded path. Each guard refuses with the same
reason wording: `<path> matched the intent's <out_of_scope or reserved> list; excluded by the intent`. An intent without
either list widens as if both lists were empty. A decomposed child intent carries copies of its parent's `constraints`,
`out_of_scope` and `reserved` lists at every depth, so every guard checks a child the same way as its root. A child has
no `scope` of its own, only `root_scope`.

An excluded file wins over any directory or glob that covers it, whether that entry sits in `scope`, `root_scope`, the
touch set or a recorded scope expansion. Only naming that exact file in `scope` or `root_scope` allows it. Every guard
resolves the paths of every list and entry through one shared normalisation before it compares them: a `./` or `../`
segment resolves to the real path, a trailing line suffix such as `:12` is dropped, a case difference counts as the same
file when the file system treats the two names as one file, and a path that climbs above the repository root matches
nothing.

- Stage 2: a `## Touch Set` entry that overlaps an excluded entry fails the plan stage with
  `plan_touch_set_out_of_scope`, also when the plan or the intent records a scope expansion for it. An entry overlaps
  when either covers the other, or when both are directories or patterns whose fixed leading parts nest, so a directory,
  a glob, `**` and the file itself are all refused. Such an entry never enters the scope expansion. An intent without a
  scope is checked for excluded paths only.
- Stage 3: every changed file is checked, also one a touch-set directory or glob covers. A changed file that an excluded
  entry matches fails the stage with `failure_reason: "touch_set_widening_excluded"` on the superseding summary row. The
  payload lists the files under `touch_set_widening_excluded` and records no scope widening, so the execution is never
  preserved and the intent's scope expansion never gains the file. The flow returns to Stage 2 within the re-plan limit;
  the planner feedback names each file and its list, says it stays excluded, and asks for a plan that does the work
  without changing it. The executor of every retry is told the same in its own prompt, under an `## Excluded files`
  heading: do the work without the file, and revert any change to it that is already on the execution branch with a new
  commit. An amended resume whose execution branch already changed an excluded file gets that instruction before its
  first executor run. At the limit the flow halts with a message naming the files. A module budget change is still
  refused at once, with no re-plan.
- Stage 4: a resolver request for an excluded path that the intent scope does not name exactly halts the review loop
  with `resolver needs out-of-touch-set edit(s) <paths> for finding(s) <ids>: <reason>`.

### Stage 3

When a passing execution (`test_pass_rate == 1.0`) changes files outside its touch set and none of them are excluded or
change `holon-config/hygiene/module_budgets.json`, Stage 3 can widen the touch set in place and keep the execution
branch and plan without a new plan when the out-of-set files are bounded companions (at most 5) or repository-rule
files:

- `env_registry.py` and `env_registry_*.py` directly in a source package whose `env_registry.py` exists on the target
  branch;
- `docs/environment_variables.md` when the target branch has such a registry;
- a `test_*.py` file under a `tests` directory that already exists on the target branch and whose target-branch text
  (never the execution branch or working tree) names the file name of a workflow file under `.github/workflows/` in the
  plan's touch set.

Repository-rule files do not count towards the 5-companion limit, while `out_of_scope`, `reserved`, module budget
refusal, and Stage 3 overlap re-admission still apply to every widened file.

When in-place widening does not apply and no excluded entry matches a file of a touch-set violation, the superseding
summary row and the Stage 3 payload carry a `scope_widening` list with one `{path, reason, stage: "execute"}` entry per
file, and the engine adds the same entries to `scope_expansion` of the checkpointed intent. The stage still fails with
`touch_set_violation` and `replan_requested: true`. The re-plan feedback tells the planner that the engine added the
files to the intent's scope expansion, that the new plan lists them in `## Touch Set`, and that they need no entry under
`## Scope Expansion`.

Before Stage 3 admits a replanned non-decomposed plan (including after a checkpoint resume), the engine checks the
intent's engine-recorded `scope_expansion` entries (`stage: "execute"`) and appends a superseding `plans.jsonl` row on
the plan branch for any missing non-excluded files so the next execution is never refused again for the same files.
Files on `out_of_scope` or `reserved` are never added, already-covered files are never duplicated, a plan with a
sub-intent list is left untouched, and a write failure stops Stage 3 before admission and before any executor starts,
naming the missing files.

When a refused execution had a recorded `test_pass_rate == 1.0`, changed no excluded or reserved file, and returns to
Stage 2 for a `touch_set_violation`, the engine checkpoints its execution branch in `replan_carry_over_execution` before
Stage 2 runs (keeping the note across an intervening `over_budget` replan). In Stage 3 of the new plan, the engine
merges the new plan into the kept execution's last commit inside an isolated temporary worktree guarded by
`merge_commit_guard`, resolves ledger-only conflicts without dropping rows from either side, publishes the result as a
partial execution branch of the new plan with a standard `failure` summary row carrying `partial_head`, clears the
checkpointed note once published on `origin`, and passes the partial branch to the executor (also for a sub-intent
replan that keeps its plan branch). Resuming from a checkpoint reuses an already-published carried branch instead of
creating a second one, and an amended plan continuing its execution branch skips carry-over. Nothing is carried when the
refused execution's tests failed or were unmeasured, when it changed an excluded or reserved file, when the new plan has
a sub-intent list, or when the commits conflict with the new plan outside `holon-knowledge/ledger/`; for the last two
the flow log names the kept execution branch and the reason (and for a conflict, the conflicting files), the old
execution branch is never moved or deleted, and the worktree has no unfinished merge afterwards.

### Stage 2

A first plan keeps its rule: a `## Touch Set` path outside the intent scope needs a recorded scope expansion, on the
plan (`## Scope Expansion`) or on the intent (`scope_expansion`). On a re-plan that follows a touch-set violation (the
checkpointed intent holds an engine-recorded `scope_expansion` entry of stage `execute`) the plan stage accepts the
violation files and every further non-excluded path outside the intent scope. Each further path is recorded as a
`{path, reason, stage: "plan"}` entry in the `scope_widening` list of the plan stage payload and in `scope_expansion` of
the checkpointed intent.

A `scope_expansion` entry the engine records is a mapping with a `stage` key. The resume refresh and `--amend-intent`
keep such entries when the intent file does not list them.

### Stage 4

The resolver asks for a file outside the boundary by marking a disposition with `requires out-of-touch-set edit:` and
the paths. The decision before the resolver runs and the decision after it use the same rule:

- an unsafe path (absolute, a pattern or one leaving the repository) halts;
- a path an excluded entry matches halts with the excluded-path reason;
- an intent that declares no scope, a request whose paths are all inside the effective touch set, and a path the loop
  already widened to once each halt as before;
- any other path widens, also when it lies outside the intent scope.

A widening appends a plans correction row (see [Ledger rows](#ledger-rows)) that adds the paths to `touch_set`, to
`scope_expansion` and to a `scope_widening` list with `stage: "review"` and a reason naming the finding, and the
resolver is dispatched again. A further request in the same review iteration is decided under the same rule at the
current execution head: an allowed one appends the next correction row and dispatches the resolver again, a refused one
halts with the refusal reason. At most five widenings happen per review iteration; a request after the fifth halts with
a reason that names the limit. The count starts again with the next iteration and with a resumed run. Within one run a
block halts once.

The correction row is committed on the `origin` head of the execution branch. Ledger commits the local execution branch
holds ahead of `origin` (a failed Stage 4 leaves its ledger rows local) are pushed first, so the local branch
fast-forwards to the row. A local branch that holds any other unpushed commit, or that cannot be fast-forwarded to the
pushed row, halts the loop with a reason that names it.

A halt writes a `blocked_on` record with `kind: "out-of-touch-set"`, the paths and the finding ids into the checkpoint.
A resumed review run that resolves the head the record names, or a head that only ledger commits separate from it (an
intent amendment row, a pushed ledger commit), decides the block again under the rule above instead of halting at once
with the recorded reason, so a block recorded under the earlier rule (no widening outside the intent scope) widens on
resume, and a block on an excluded path widens after the amendment that lifts the exclusion. A record whose head a code
commit has left behind is dropped. A record written before the `kind` mark existed is recognised by its non-empty
`paths` list.

### Continuing a halted flow

- A flow halted on a path that is not excluded continues with a plain resume
  (`holon flow <intent file> --checkpoint <checkpoint>`): Stage 3 re-plans with the widened scope, and Stage 4 decides
  the recorded block again.
- A flow halted on an excluded path, or on a difference between the intent file's scope and the recorded intent row,
  continues with `holon flow <intent file> --checkpoint <checkpoint> --amend-intent` after the intent file is edited
  (the path added to `scope`, or removed from `out_of_scope` or `reserved`). The engine commits and pushes an amendment
  row on the intent branch and, when the checkpoint has one, on the execution branch (see [Ledger rows](#ledger-rows)),
  and the plan stage then reads the amended scope. An amendment that changes only `scope`, `out_of_scope`, `reserved`,
  `required_files` or `scope_expansion` keeps the requested or checkpointed resume stage, so a flow halted in Stage 4
  resumes in Stage 4 with the same intent id, plan and execution; any other amendment rewinds to planning. A failed
  commit or push of the amendment row refuses the resume before any stage runs and names the cause.
- When `--amend-intent` adds a file to `scope` and keeps the plan branch (both in a flow that was never split and in the
  parent plan of a split flow, also when no sub-intent planned or widened the file), the plan touch set takes it over so
  Stage 5 accepts it. Before the amendment row is committed, the widened touch set is admitted under `admission_lock`
  with `decide_admission` (without `record_admission`, so the checkpoint is not written) using the current command's
  `--dry-run` and `--allow-overlap` switches rather than stored checkpoint flags, with its `--supersedes` numbers added
  to the checkpointed ones and without the files the same amendment gives up, and recorded in the host widening store
  (`~/.holon/flow-trust`). Files also named in `out_of_scope` or `reserved`, `holon-config/hygiene/module_budgets.json`
  without `module_budget_change`, whole-tree ratchet or gate files (read from the target branch after a fetch of origin,
  which a dry run skips; a failed fetch ends the command non-zero), directory entries (also when written without the
  trailing slash) and glob patterns are never taken over and each is named with its reason in command output; an
  unreadable ratchet list ends the command non-zero. A refused admission (naming the file and holder), an unwritable
  host record or a failed amendment row commit, also of the row of a sub-intent, rolls back any host widening, leaves
  the checkpoint unchanged and leaves the file refused by Stage 5; the same command run again reuses a row that was
  already pushed. A later `--amend-intent` that removes the file from `scope` or names it in `out_of_scope` or
  `reserved` withdraws only the `"amendment"`-origin host entry so Stage 5 refuses it again, also when the amendment
  that added the file failed before its checkpoint was saved and the intent file is back at the checkpointed scope, or a
  retry no longer lets the file be taken over (for example without `module_budget_change`), while entries from the plan
  itself, review or execution widenings, legacy host records and `flow/stages/parent_takeover.py` stay admitted. The
  plan row an execution widening writes leaves out a file that only an amendment holds, so the row cannot keep the file
  admitted after its removal. A review widening likewise does not carry over a removed file that an earlier correction
  row lists, unless the plan or another widening holds it. When a removal fails before its checkpoint is saved, Stage 5
  refuses the file until the next `--amend-intent`: one that keeps the file in `scope`, also with the intent file back
  at the checkpointed scope, admits it and takes it over again, or names it with the reason. Not covered: an amendment
  that only lifts an exclusion or adds `module_budget_change` for a file already in `scope` (Stage 5 keeps refusing such
  a file, also after later amendments that keep it in `scope`, until one amendment removes it from `scope` and a later
  one adds it again), and an amendment that plans anew on a new plan branch. A `--dry-run` writes no host record, ledger
  row or checkpoint.
- A new intent for a work item that already has an unfinished intent sharing a scope path is refused in Stage 1. The
  refusal leads with the supported path, amending the intent and resuming the unfinished flow from its checkpoint with
  `--amend-intent`, states that a fresh intent for unfinished work is refused, and names the unfinished intent. A
  deliberate re-cut override is accepted only when the intent file's `recut` object names the unfinished intent with a
  reason (see [Ledger rows](#ledger-rows)) and `HOLON_MAINTAINER_AUTH` matches the first line of the maintainer token
  file; without the token the refusal names the variable. An intent of the same work item with a disjoint scope is a
  separate slice and is not refused. An intent that an accepted re-cut superseded no longer blocks, so a later re-cut
  names only the unfinished successor.

### Ledger rows

The field lists are in [ledger_schema.md](ledger_schema.md); this section describes the rows the widening writes.

Scope widening (`scope_widening`, optional) is a list of `{path, reason, stage}` entries, one per path the engine
widened a flow to, with `stage` naming where the widening was decided: `execute` (a touch-set violation in Stage 3),
`plan` (a further path on the re-plan that follows a violation), `review` (a Stage 4 out-of-touch-set widening) or
`amendment` (an `--amend-intent` resume). It is written on the superseding `touch_set_violation` execution summary row
(`execute`), on the Stage 4 plans correction row (`review`, next to `scope_expansion`) and on the amended intent row
(`amendment`). The `plan` entries are kept in the Stage 2 payload and, like the `execute` entries, in `scope_expansion`
of the checkpointed intent; no ledger row carries them. Rows without the field read back as before, and readers that do
not know the field ignore it. The Stage 4 plans correction row is a superseding plan row (`ledger_revision + 1`,
`correction_recorded_by: "stage4-review-loop"`) that adds the widened paths to `touch_set`, a `{path, reason}` entry per
path to `scope_expansion` and the same entry with `stage: "review"` to `scope_widening`.

Amended intent rows: a `holon flow <intent file> --checkpoint <checkpoint> --amend-intent` resume appends one intent row
with `status: "amended"`, `amended_at`, the intent file's user-authored fields and the same `branch` value as the
intent's original row. It also repeats `parent_intent_id`, `sub_intent_depth` and `repairs_base` of the checkpointed
intent, so the newest row of an amended sub-intent still names its parent. The engine commits and pushes the row itself
(`intent: record amendment row for <branch>`), first on the intent branch and then, when the checkpoint has one, on the
execution branch, before any stage runs; a failed commit or push refuses the resume and names the cause, and the flow
worktree is left without an uncommitted ledger change. Before the row is appended on a branch, ledger commits the local
branch holds ahead of `origin` are pushed, so the row lands above them and the local branch fast-forwards to it. A local
branch that holds any other unpushed commit refuses the resume before a row is pushed on either branch, and a local
branch that cannot be fast-forwarded to the pushed row refuses it after the push; running the same command again records
no second row. The original row is never rewritten. The row carries `ledger_revision`, the newest revision of the
intent's rows on that branch plus one (so at least `2`), because readers of the merged ledger identify an intent row by
`branch`, `ledger_revision` and `entry_type` and would drop a second row that only repeats the `branch`. It carries a
`scope_widening` entry (`stage: "amendment"`) for each path the amendment adds to `scope`, removes from `out_of_scope`
or `reserved`, or takes over again after a removal whose checkpoint was not saved. A retry skips a branch whose newest
row for the intent already equals the amendment apart from `amended_at`, `created_at`, `ledger_revision` and the
`scope_widening` entries of paths taken over again. The last matching row wins for the planner (`load_intent_data`) and
for the plan stage's check of the intent scope against the recorded row, so both read the amended scope. Known limit:
the executor container (`sandbox_executor/entrypoint/execution_args.py`) reads the first matching intent row, so it
keeps the original row after an amendment; it uses that row for the execution prompt, the target branch and the
action-log switches, not for a scope check, and the host guards read the checkpointed intent.

Re-cut (`recut`, optional): a new root intent row carries
`recut: {"supersedes_intent": "<intent id>", "reason": "<text>"}` when its intent file declares that it replaces an
unfinished earlier intent of the same `work_item`. Stage 1 refuses a new root intent with a `work_item` when an earlier
root intent of that work item is unfinished (not recorded in the target branch's `intents.jsonl` and without a
`/calibrated` branch on `origin`) and shares a scope path, unless `recut` names that intent and gives a non-empty reason
and the maintainer authorisation token is presented (`HOLON_MAINTAINER_AUTH` equal to the first line of the maintainer
token file). The supported path for unfinished work is amending the intent and resuming its flow; the override is for
the maintainer only. The intent creator copies the object, with its reason, onto the row unchanged. Rows without the
field read back as before. Child intents and a reused intent branch are never checked. An unfinished intent is
superseded, and no longer blocks, once a `recut` with a non-empty reason names it on a row of the same `work_item` that
the guard reads: a row of the target branch's `intents.jsonl` (the successor is merged) or the newest row of another
unfinished intent (the successor is unfinished and blocks in its place). A second re-cut therefore names only the
unfinished successor.
