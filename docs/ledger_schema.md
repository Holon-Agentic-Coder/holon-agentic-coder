# ledger_schema.md

This document defines the **Evolution Ledger** schema for Holon. The ledger is an **append-only, write-once** event log
that captures every intent, plan, action, result, and measurement with full traceability back to git.

The ledger enables:

- auditability (“why did the system do this?”)
- calibration (“how accurate were predictions?”)
- evolution (“what patterns should be promoted to the KB?”)
- routing ROI (“did deeper models pay off?”)

---

## Core principles

### 1) Append-only, immutable

- Ledger records are never updated in place.
- Corrections are recorded as **new events** (e.g., `ledger_correction`).

### 2) Event-sourced

- System state is derived from the ordered sequence of events.
- The ledger is the authoritative history of what happened.

### 3) Git-addressable

Every meaningful artifact is traceable to git:

- branch names
- commit SHAs
- diffs
- tags
- rebase/merge actions

### 4) Metrics are first-class

For each plan/execution we record:

- predicted metrics
- actual metrics
- calibration errors
- estimator versions used

### 5) Deterministic IDs

Ledger entries refer to stable IDs:

- `intent_id`
- `plan_id`
- `variant_id`
- `agent_id`
- `run_id`
- `sandbox_id`

---

## Storage format

### Canonical 3-Ledger Architecture (JSON Lines)

Holon maintains strictly three append-only ledgers under `holon-knowledge/ledger/`:

1. **`intents.jsonl`**: Intent registration, goals, constraints, entropy budgets, and hierarchy links.
2. **`plans.jsonl`**: Competing plans, predictions ($P(\text{success})$, $\Delta S$, EV), and model routing metadata.
3. **`executions.jsonl`**: Execution summaries, Stage 4 PR review summaries and actions, Stage 5 calibration actions,
   and chronologically interleaved micro-actions (see the flow stage record matrix below).

- Directory: `holon-knowledge/ledger/`
- Encoding: UTF-8
- Each line: one valid JSON object (one event or record)
- Ordering: strictly chronological append-only order under `LedgerLock`

#### Retirement of Auxiliary Ledgers

Auxiliary ledgers such as `actions.jsonl` and `reviews.jsonl` are **strictly retired and prohibited**. Previously,
discrete action logging or review feedback was occasionally split into separate files. This fragmented the provenance
trail, complicated atomic multi-process writes, and broke unified downstream query engines. In the canonical
architecture, all discrete micro-actions (`entry_type: "action"`, such as `ACT-REV`, `ACT-FIND`, `ACT-POST`, tool
operations) and lifecycle summaries (`entry_type: "summary"`, such as `E-...`, `REV-...`) MUST be interleaved
chronologically inside `executions.jsonl`.

#### Concurrency & Interleaving Protection: `LedgerLock`

To ensure thread- and process-safe append operations across concurrent agent containers, subagents, and tools, all
ledger appends are guarded by `LedgerLock` (`sandbox_executor.ledger.LedgerLock`).

- **Mechanism**: POSIX advisory file locking (`fcntl.flock` with `LOCK_EX | LOCK_NB`) on dedicated lock descriptors.
- **Contention Handling**: Bounded exponential backoff with randomised jitter and a configurable timeout (default:
  10.0s).
- **Durability**: Explicit `flush()` and `os.fsync()` calls upon release before closing the file descriptor,
  guaranteeing on-disk persistence without torn writes or interleaving.
- **Graceful Fallback**: On platforms or filesystems without flock support, logs a warning and appends unlocked.
- **Pure-Append Guarantee**: Every ledger write holds `LedgerLock` and is a pure append, except resolving a ledger that
  holds git conflict markers, which is rewritten in place under the same lock with one side's rows kept in place.
  `assert_ledger_prefix` checks, inside every `atomic_ledger_append` window, that the bytes held before the write are a
  byte prefix of the bytes afterwards. A conflict resolution is checked by `assert_resolution_keeps_rows` instead (the
  kept side is also checked before the file is touched): the written file must equal the resolution and keep every kept
  row, in order. Both fail closed with `LedgerRewriteError`, which every caller lets propagate so the stage stops before
  a rewritten ledger is committed or pushed. The guard covers each write window; no code path rewrites a ledger between
  appends. Conflict resolution never moves a kept row: it inserts each of the other side's lines that the kept side
  lacks at its `created_at` slot (after every kept row no later than it; an untimed line takes the instant of the line
  before it, or goes last when none has one), and never deduplicates by key or re-serialises rows (an identical line is
  not repeated). Failed and dry-run stages never stage a ledger. Appends go to [fragments](ledger_fragments.md) until
  `holon ledger promote`.

#### Flow Stage Record Matrix

Every `holon flow` stage writes to the target repository's own `holon-knowledge/ledger/`. In Stages 1-3 the rows are
written by the role containers the flow dispatches -- the same intent-creator, planner and executor entrypoints that
`holon intent`, `holon plan` and `holon execute` launch -- and each container commits them on the branch it creates; the
host then pushes that branch. In Stages 1-3, the flow writes only the plan-row back-fill of an older planner image's row
(see the Stage 2 row) and the Stage 3 rows the Stage 3 row names. In Stages 4 and 5 the rows are appended by the stage
functions in `sandbox_executor/flow.py`. The planner and executor entrypoints (`sandbox_executor/entrypoint/planner.py`,
the `sandbox_executor/entrypoint/executor/` package) append further Stage 2 and Stage 3 rows, listed below the table.

| Stage             | Ledger file        | Rows appended                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| ----------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1. Intent         | `intents.jsonl`    | One intent row (the intent payload with `status: "proposed"` and `created_at`), appended by the intent-creator container (`sandbox_executor/entrypoint/intent_creator.py`) on the new intent branch, or on the new child plan branch for a sub-intent. Nothing is appended when the intent branch already exists on `origin`: the flow reuses it without dispatching. A re-cut intent row carries `recut`, and an `--amend-intent` resume appends one `status: "amended"` intent row (`amended_at`, `ledger_revision`, `scope_widening`) on the intent and execution branches; see [touch_set.md](touch_set.md#ledger-rows).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| 2. Plan           | `plans.jsonl`      | One plan row (`plan_id`, the plan metrics and `ev`, `plan_file`, `status: "proposed"`, `entropy`, `entropy_budget`, `decomposition_decision`, `touch_set` and, when decomposed, `sub_intents`), appended by the planner container (`sandbox_executor/entrypoint/planner.py`) with `plans/{intent}/{plan_id}.md` on a new plan branch for a root intent, or on the existing sub-intent branch for a sub-intent, where a re-plan appends a row with the next `ledger_revision`. The flow reads the row back. Only when the newest plan row lacks `decomposition_decision` (an older planner image) does the flow, before dispatching the Stage 3 executor, append one superseding plan row (the planner's row plus the decision fields, `ledger_revision + 1`, `decision_recorded_by: "flow"`) in a temporary worktree and push it to the plan branch; readers take the newest matching row. A Stage 4 touch-set widening appends one superseding plan row on the execution branch (`scope_expansion`, `scope_widening`, `correction_recorded_by: "stage4-review-loop"`); see [touch_set.md](touch_set.md#stage-4).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| 3. Execute        | `executions.jsonl` | One execution summary (`entry_type: "summary"`, `execution_id` `E-...`), appended by the executor container on the new execution branch. When that branch changes nothing outside `holon-knowledge/ledger/`, `plans/` and `executions/` relative to its plan branch and its newest summary row has any status other than `failed`, `failure`, `decomposed` or `over_budget` (in practice the executor's `success`), `flow.py` appends one superseding summary (`status: "failed"`, `failure_reason: "empty_diff"`, higher `ledger_revision`, no `test_pass_rate`) in a temporary worktree and commits and pushes it to the execution branch. With `--allow-overlap`, before dispatch `flow.py` also appends one `admission_override` row (`entry_type` and `kind` `"admission_override"`, the conflicts or refusal reason) on the plan branch, which the execution branch inherits. A flow admitted after an overlap wait gets one `plan_refresh` row (`entry_type` and `kind` `"plan_refresh"`, `refreshed_to` the target commit merged into the plan branch) on the plan branch before dispatch; see [plan_refresh.md](plan_refresh.md). When a successful non-empty diff changes files outside the plan's touch set, `flow.py` appends one superseding summary in the same shape with `failure_reason: "touch_set_violation"` (and a `scope_widening` list) or `"touch_set_widening_excluded"` and a `summary` naming the files. See [touch_set.md](touch_set.md), also for `admission_override` rows.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| 4. PR review loop | `executions.jsonl` | Per iteration: one `ACT-REV` evaluation row, one `ACT-REV` row per reviewer (see the reviewer keys below) and one `ACT-FIND` row per finding (each reviewer finding, and each `FIND-DIRTY`, `FIND-REF` or `FIND-CI` mergeability or CI finding). New runs write no `ACT-RES` row: there is no automatic resolver, and the loop stops after the first iteration that is not approved (historical `ACT-RES` rows stay valid). Once per loop that runs an iteration: `ACT-POST` (consensus posting, even when posting fails) only when a post was attempted: the loop ended in a consensus approval or at its iteration cap, at least one reviewer completed and no infrastructure step failed (a resolver error, a failed gate, a budget stop, an unresolved ref, unmeasured tests, a failed reviewer turn, the no-convergence halt or any halt before the cap posts nothing and writes no `ACT-POST`; the summary's `review_post_withheld` names the reason, `null` otherwise), a `REV-...` summary and an action event, including a loop that halts after an iteration because tests were not measured. When no reviewer completed, or the target, the diff or the ensemble failed, nothing is posted and no `ACT-POST` is written. A host run outside a sandbox refuses before any iteration and appends only the `failed` `REV-...` summary naming the refusal and the action event. When the empty-diff guard refuses the PR, no iteration runs and no `ACT-POST` is written: an `empty_diff` refusal appends nothing, and a `diff_unverified` refusal appends only a `failed` `REV-...` summary naming the refusal and the action event. A failed consensus post writes the `ACT-POST` failure row and turns the loop into `post_failed`: the summary is `failed` and names "consensus post failed". When the container entrypoint cannot resolve or check out the target, it appends exactly one `ACT-REV` failure row (`action_origin: "pr_review"`, labels `review`, `review-loop`, `preparation`, redacted `error_context`) and nothing else, and only when `holon-knowledge/ledger/` exists. Dry runs append nothing. |
| 5. Calibration    | `executions.jsonl` | One `ACT-CAL` action (`action_origin: "calibration"`), committed with `plans/{intent}/{plan_id}_calibration.md` on the `/calibrated` branch. Then reconciliation events (`event_type: "reconciliation"` for the execution branch, plus `ttl_expiration` events for stale `unknown` actions), committed in a follow-up commit on the same `/calibrated` branch. When calibration fails, an `ACT-CAL` row with `outcome: "failure"` and the reconciliation events are appended but left uncommitted (see Known gap). No summary row is written.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

Plan row `entropy_budget` (number, `>= 0`, optional on historic rows): the entropy budget the planner showed the
planning agent and the executor enforces. New rows always carry it. It is resolved by
`sandbox_executor.budgets.resolve_entropy_budget`: a valid value on the plan row, else the intent row's
`entropy_budget`, else `DEFAULT_ENTROPY_BUDGET` (`15.0`). Historic rows without it are never rewritten.

Plan row decomposition decision (optional on historic rows): the planner records the outcome of `should_decompose`
(`sandbox_executor/decomposition_rule.py`), applied to the committed plan file, so Stage 3 executes only that decision:
`decomposition_decision` (`"execute"`, `"decomposed"` or `"over_budget"`), `entropy`, `entropy_budget` and, only when
`decomposed`, `sub_intents` (the parsed `{slug, description, goal}` list). Writer and readers share
`DecompositionDecision.to_plan_fields()`/`from_plan_row()`; any other recorded shape fails Stage 3 before dispatch. A
historic row without the field is decided by the same rule and, in a flow run, superseded once by a flow row (the
planner's fields plus the decision, a fresh `created_at`, `ledger_revision + 1`, `decision_recorded_by: "flow"`); a
direct `holon execute`, or a flow run whose back-fill write failed, decides it in the executor. A `sub_intents` item may
carry `delivers` (list of strings, optional): the full texts of the intent's acceptance criteria this part completes
alone. Only the planner writes it, in its plan row, from the item's nested `Delivers:` numbers
(`sandbox_executor/criterion_owners.py`), and `description` then shows the texts; historic and flow back-filled rows and
items without a valid number carry none, and older readers ignore it. A part's acceptance check asks only the card
criteria its `delivers` and no other part's names; the parent's pull request judges every criterion. One `delivers` that
is not a list of strings switches ownership off for the whole row: no part is asked a criterion, and the flow continues.

Shortened branch names (optional field, written only when a name was shortened to fit the 255-character ref limit; see
`docs/git_flow.md` section 2.5.1): an intent row records `original_slug` (the unshortened slug; `slug` holds the one
used). Plan and execution names carry only the runner's ticker and the model code (section 2.5.2), so new plan and
execution rows never record `original_agent` or `original_model`; older rows written by the retired label shortening may
still carry them, and readers accept them.

Child intent rows: when Stage 3 runs a recorded sub-intent list, the flow creates each child through the same Stage 1
intent creator, so each child appends an ordinary intent row on its own branch, which is a plan branch nested under the
deciding node (`I-.../P-.../P-.../_`) and on which Stage 2 then commits the child's plan. Its payload carries `slug`,
`description`, `goal`, `parent_intent_id`, `target_branch` (the deciding node's branch, equal to `deciding_branch`
below, in practice the plan branch; historic rows are never rewritten), the parent plan's resolved `entropy_budget` when
one was recorded, the parent's `labels` when present, and `sub_intent_depth` (integer, `>= 1`): the child's nesting
level below the root intent. Root intent rows normally omit the field and are read as depth `0`; missing or non-numeric
values are also read as `0`. The flow refuses to run a sub-intent list whose children would exceed
`sandbox_executor.budgets.MAX_SUB_INTENT_DEPTH` (`2`).

`sub_intent` (object, optional) on an intents row says which sub-intent the row's own `branch` serves:

- `slug` (string): the slug of the item in the deciding node's sub-intent list, or `sub-intent-{n}` when it has none.
- `acceptance` (string): the item's goal, else its description, else the slug.

Any `P-` or `E-` branch may have such a row, also a plan directly under the root intent. Only the newest row with the
field whose `branch` is the branch itself counts; a row inherited from an ancestor describes that ancestor. A resume
uses the field to find the branch of an item, the first commit on the branch repeats both values, and
`holon flow-status` prints the slug beside the branch. The role is never read from a branch name. Rows without the field
stay valid: root intents and children of the older `--{n}-{slug}` form do not have it, and no historic row is rewritten.

Child intent rows also record the node that decided the split, under which the child's branch nests (see
[Git Flow](git_flow.md#22-sub-intent-branch-nested-under-the-deciding-node)): `deciding_branch` (the deciding node's
branch, for a plan-decided split the plan branch `I-.../P-.../_`), `parent_plan_id` (the deciding plan, when a plan, an
execution of that plan or a review decided the split; a review-decided split may nest under the reviewed plan or the
reviewed execution), and `parent_execution_id` (when an execution decided the split, or a review-decided split nests
under the reviewed execution); the list item it came from is identified by its own `goal` and `description`. Siblings
under one deciding node each get their own plan ID, so their branches cannot collide. A sub-intent promoted to its own
root intent records its source plan (`parent_plan_id`), so its lineage is not lost.

Stage 2 planner entrypoint rows: when a plan turn breached its turn, stall or stage budget and the plan was not
recovered (the resume or re-prompt did not finish, or no stage time was left for one), one `ACT-BUDGET` action
(`category: "budget"`, `stage: "plan"`) in `executions.jsonl` under the `P-...` `plan_id` as its `execution_id`, written
by `record_budget_failure` (`sandbox_executor/turns.py`) and committed to the plan branch together with any salvaged
partial plan; no `plans.jsonl` row is written for that plan (see
[Budget Breach Actions](#budget-breach-actions-act-budget)).

Stage 3 executor entrypoint rows (all in `executions.jsonl`, under the same `E-...` `execution_id`):

- Its own execution summary (`entry_type: "summary"`) -- `status: "failed"` with `failure_reason: "empty_diff"` when the
  run changed nothing outside the excluded paths, or `"diff_unverified"` when that diff could not be computed -- plus a
  superseding failure summary when the branch integrity check or the pre-push sync fails.
- On a Stage 3 resume that finds an interrupted run's uncommitted edits, the flow commits them as partial work on the
  failed execution branch and appends one superseding summary (`status: "failure"`, `failure_reason: "interrupted"`,
  higher `ledger_revision`, `partial_head`, `salvaged: true` and `salvaged_file_count`, a count and never contents). No
  fourth ledger is added.
- With action logging enabled (`is_action_logging_enabled()`): a `command_execution` action for the agent run ("Executed
  agent ...") and a `git_mutation` action for the commit ("Committed execution changes: ..."), plus a `doc_update`
  action when markdown is formatted and a `git_mutation` action when a corrupted repository is re-initialised.
- When the plan row records `decomposition_decision: "decomposed"`: a summary with `status: "decomposed"`, `entropy`,
  `entropy_budget` and `plan_decision` (`plan_id`, `plan_branch`, `decision: "decomposed"`, `sub_intent_count`), a
  reference to the plan row's list that never copies it, and, with action logging enabled, a `plan_decomposition`
  action. Historic `decomposed` summaries that carry `sub_intents` stay valid but are no longer read by the flow, which
  runs the children from the plan row. The executor writes no `intents.jsonl` row; the flow creates each child intent
  through the normal Stage 1 intent creator.
- When the plan row records `over_budget` (the plan entropy exceeds its entropy budget and the plan lists no sub-intent
  list): a summary with `status: "over_budget"`, `entropy`, `entropy_budget` and a `summary` message and, with action
  logging enabled, a `plan_decomposition` action with `outcome: "failure"`. The agent is not run and no `intents.jsonl`
  row is written; the flow re-plans or fails the stage.
- When the implementation turn breached its turn, stall or stage budget: one `ACT-BUDGET` action (`category: "budget"`,
  `stage: "execute"`), written unconditionally (not gated on action logging) by `record_budget_failure` (see
  [Budget Breach Actions](#budget-breach-actions-act-budget)).

Stage 4 and Stage 5 action rows keep their historical field order and identifier formats:

- `ACT-REV`, `ACT-FIND`, `ACT-RES` (historical only) and `ACT-POST` use `execution_id` values
  `REV-ITR-{iteration}-{ts}`, `REV-FIND-{iteration}-{ts}`, `REV-RES-{iteration}-{ts}` and `REV-POST-{ts}`, with
  `action_origin: "pr_review"`.
- The review summary id is `REV-{ts}-{hex8}-{agent}`; historical `REV-{ts}-{agent}` ids stay valid. Plan files live at
  `plans/{intent}/{plan_id}.md` (the full intent path, so child intents and plans nested under a plan mirror their
  branch) and `plan_file` records that path; plans created before this layout were moved there once by
  `scripts/migrate_plan_layout.py`, the only rewrite of `plan_file` and `calibration_report_path` the append-only rule
  has allowed. Plan IDs are keyed by their intent: the duplicate check fails on a repeated (intent, plan ID) pair at one
  `ledger_revision` (a superseding row with a higher revision passes, and one plan ID under two intents passes) and
  names both conflicting rows (parent, agent and `created_at`) in its error.
- A per-reviewer `ACT-REV` row keeps the evaluation row's keys and adds, before `created_at`, `review_reviewer_index`,
  `review_agent`, `review_model`, `review_status` (`COMPLETED` or `FAILED`), `review_verdict` (`APPROVED`,
  `CHANGES_REQUESTED`, or `null` for a failed reviewer) and `review_counts` (`critical`, `important`, `nit`). Its
  `outcome` is `success` only for a clean approval; a failed reviewer carries its redacted, bounded `error_context`. A
  reviewer finding's `ACT-FIND` row carries one finding id (`FIND-R{reviewer}-{iteration}-{n}`), its `review_severity`,
  the bounded summary as `error_context`, and adds `review_reviewer_index`, `review_file` and `review_line`. Report text
  is never written to the ledger.
- When a resolver pass fails its pre-push test run, the loop appends one `failure` `ACT-RES` row (`execution_id`
  `REV-RES-{iteration}-{ts}`, labels `["review", "resolver", "iteration-N", "rejected-attempt"]`). Beyond the common
  action fields it carries the optional `rejected_patch` (workspace-relative path of the redacted diff under
  `.holon/review/rejected/`; the container result also carries the redacted, capped patch text, which the host writes
  there when the container's file did not survive) and `failed_tests` (a list of test node ids), and the redacted test
  summary (the `short test summary info` section and the counts line) is its `error_context`. Older rows lack both.
- A void correction row (`ACT-COR-{ts}-{hex8}`) marks an earlier row as void without editing it: it reuses the voided
  row's `execution_id`, `target`, `review_iteration`, `review_finding_ids` and `introduced_by_action_id`, sets
  `parent_action_id` to the voided `action_id`, `action_origin: "operator"`, `outcome: "success"`, a null
  `review_disposition` and `rejection_reason`, labels `["ledger-correction", "void", ...]` and an `error_context` naming
  why the voided row is false. Readers that honour corrections skip a row named by a void row's `parent_action_id`.
- A plans correction row corrects a wrong `plans.jsonl` row without editing it. It repeats every field of the row it
  supersedes (the same `plan_id`, `intent_branch` and `plan_file`), replaces only the wrong metric fields (`p_success`,
  `entropy`, `impact`, `cost`, `learning_value`, `ev`) with the plan file's Overall Plan Metrics values, sets
  `ledger_revision` to the highest existing revision for that (intent, plan ID) plus one (so at least `2`) and a fresh
  `created_at`, and adds provenance: `corrects_revision` (the superseded revision), `correction_reason` (for example
  `"per_step_metrics_table"`) and `corrected_by` (`"operator"` or `"flow"`). The superseded line stays as written (Core
  principle 1, `holon-config/world/constraints.md` §3); the (intent, plan ID, revision) duplicate check already accepts
  the superseding row. Readers take the matching plans row with the highest `ledger_revision`, ties going to the later
  `created_at` instant and a full tie to the last line; this also selects the flow's `decision_recorded_by: "flow"` row.
  Stage 5 calibration (`sandbox_executor/calibration_predicted.py`) cross-checks the selected row against the plan
  file's `## Overall Plan Metrics` table and the execution summary's `predicted_metrics`. An `ev` difference above
  `0.01` between the selected row and the plan file fails Stage 5 closed with `PlanEvMismatchError`, naming both values
  and the plan file, and writes no report. Every other field, and the execution summary, stays advisory: a difference
  above `0.01` logs a warning naming both values and calibration still uses the selected row. Stage 2
  (`sandbox_executor/plan_ev_sync.py`) computes the EV once, rounds it once to 4 decimals and writes that one value to
  both the plans row `ev` and the plan file's `ev_pred` row (replacing the planner agent's number or inserting the row);
  it re-reads both after the append and fails the plan attempt when they differ. Historic plans rows were written from a
  per-step metrics table by an old parser bug (for example `ev` `7.38` instead of `52.26`), which motivates this row.
- `ACT-CAL` uses `execution_id` `CAL-{plan_id}-{ts}`, `category: "doc"` and labels
  `["calibration", "stage-5", plan_id]`. Beyond the common action fields it carries `plan_branch`, `execution_branch`,
  `evaluated_commit_sha`, `predicted_metrics`, `actual_metrics`, `calibration_deltas` and `calibration_report_path` (new
  rows add `touch_set_accuracy`, see [touch_set.md](touch_set.md), then `calibration_agent` and `calibration_model`, the
  runner and model that ran Stage 5 (after a checkpoint resume with a changed `--agent` or `--model`, the resumed ones;
  for a standalone `holon calibrate`, the execution row's attribution), and `plan_agent` and `plan_model`, from the
  selected plans row; the report shows them as `Evaluating Agent` and `Plan Agent`). Each committed run appends a new
  `ACT-CAL` row. A failed Stage 5 run (after its bounded retries) appends one uncommitted `failure` row, writes no
  report and commits and pushes nothing; a `--from-stage calibrate` resume commits the row with its next reconciliation
  commit. The failure row's `calibration_report_path` is the path the report would have had.
- Failure `error_context` values that can carry external output (the `ACT-POST` posting error and the failure `ACT-CAL`
  calibration error) are redacted, then truncated to 2000 characters.

Write rules for every stage:

- **Serialised and validated**: all rows are appended under `LedgerLock`. The Stage 4 `ACT-REV`, `ACT-FIND` and
  `ACT-POST` rows and the Stage 5 `ACT-CAL` row go through
  `sandbox_executor.ledger.try_append_action_record(..., preserve_shape=True)`, which passes every string in the row
  (including `error_context`) through the canonical `CredentialRedactor`, validates the row against `ActionRecord` and
  then writes it verbatim. Invalid rows are rejected before anything is written. The Stage 3 executor entrypoint's
  action rows are built as `ActionRecord` objects and written by `append_action_record`. Other action-shaped rows -- the
  Stage 4 action event written by `append_action_event` and the reconciliation events written by `reconcile_records` --
  use their own writers and are not validated against `ActionRecord`. Stage 4 integrations should call
  `sandbox_executor.flow.record_review_action()` rather than writing to the file directly; integrations without a
  `FlowContext` call the context-free `sandbox_executor.ledger.try_append_action_record(..., preserve_shape=True)`,
  which applies the same validation, LedgerLock and fail-loud reporting.
- **Fail loud**: no fallback ledger file is ever written. In Stages 1-3 a failed append of the intent row, the plan row,
  the executor's `decomposed` or `over_budget` summary, or the executor's superseding failure summaries raises inside
  the role container, which exits non-zero; the flow then fails the stage and halts the pipeline. The executor catches a
  failed append of its own execution summary and logs a warning, and the flow then fails Stage 3 because the execution
  branch carries no summary row for that execution. The executor's action rows are best effort: a failed append is
  suppressed. A failed write of the flow's superseding empty-diff row is logged and named in the stage error, and Stage
  3 fails either way. When a row a Stage 4 or Stage 5 stage function in `flow.py` appends fails, the failure is logged
  at `WARNING` with the ledger path and exception, and mirrored into the flow context log shown to the operator; those
  rows (action rows, the Stage 4 `REV-...` summary and the Stage 5 `ACT-CAL` row) never abort their stage.
- **Suppression**: dry runs append nothing, including the Stage 5 reconciliation events (the review loop logs how many
  rows it suppressed). `holon calibrate` with `skip_commit` appends no `ACT-CAL` row.
- **No backfill**: only new executions gain these rows. Historical records are never synthesised.
- **Known gap**: the review loop does not commit `executions.jsonl`. Stage 4 rows only reach git when a later commit
  includes the ledger, for example the Stage 5 calibration commit in `holon flow`. A review run in a throwaway container
  clone leaves them uncommitted, which is also why `holon flow` Stage 4 cannot yet route its reviewer turns into the
  `review-loop` container and read the rows back. Likewise, when `run_calibrate()` raises with no retries left
  (including a `CalibrationCommitError` when a git hook or signing rejects the calibration report commit), Stage 5 fails
  (`calibrate: failed`): it writes no report, appends only an `ACT-CAL` row with `outcome: "failure"` to the
  working-tree `executions.jsonl`, skips reconciliation and promotion, commits and pushes nothing, discards an empty
  `/calibrated` branch and keeps the checkpoint at `calibrate`. After a rejected report commit the real report stays
  uncommitted, and the success `ACT-CAL` row appended for that commit stays uncommitted ahead of the failure row. A
  `--from-stage calibrate` resume commits the uncommitted rows as a pure append; otherwise the operator must commit or
  discard them. `holon calibrate` exits non-zero on a rejected report commit.

**Why JSONL?**

- streaming-friendly
- simple to diff
- append-only naturally
- easy to query with tools (`jq`, Python)

---

## Common envelope (required fields)

Every ledger event MUST contain:

- `schema_version` (string)  
  Example: `"1.0"`
- `event_type` (string)  
  Example: `"intent_created"`
- `ts` (string, ISO-8601 UTC)  
  Example: `"2026-02-24T03:12:45Z"`
- `seq` (integer, monotonically increasing within a ledger file)  
  Example: `1842`
- `run_id` (string, unique per orchestrator run / session)  
  Example: `"R-20260224-0312-8c1d"`
- `agent_id` (string)  
  Example: `"agent-planner-07"`
- `host` (object)
  - `hostname` (string)
  - `platform` (string)
  - `repo_root` (string)
- `git` (object)
  - `repo` (string) — optional remote URL or logical name
  - `branch` (string)
  - `head_sha` (string)
  - `dirty` (boolean)

**Minimal envelope example**

```json
{
  "schema_version": "1.0",
  "event_type": "intent_created",
  "ts": "2026-02-24T03:12:45Z",
  "seq": 1,
  "run_id": "R-20260224-0312-8c1d",
  "agent_id": "agent-orchestrator-01",
  "host": {
    "hostname": "runner-01",
    "platform": "linux",
    "repo_root": "/repo"
  },
  "git": {
    "repo": "origin",
    "branch": "I-1771890200-bootstrap-metrics/_",
    "head_sha": "abc123",
    "dirty": false
  },
  "payload": {}
}
```

---

## Identity and naming fields

### Canonical ID vs. branch-ref rule

Defined in [`docs/git_flow.md` section 2](git_flow.md#2-branch-naming-convention):

- **Bare ID fields** (`intent_id`, `plan_id`, `execution_id`, `parent_intent_id`, `parent_plan_id`,
  `parent_execution_id`) are always bare identifiers and never end in `/_`.
- **`..._branch` fields** (`intent_branch`, `plan_branch`, `execution_branch`, `parent_intent_branch`,
  `deciding_branch`) are full git branch refs ending in `/_` (`target_branch` is `main` for root intents or the deciding
  node's `.../_` ref for sub-intents).
- **The `/_` leaf suffix appears only on git branch refs**, never on bare IDs.
- **Legacy fields (historic rows are never rewritten):**
  - `branch` on `intents.jsonl` rows: historically stored as a bare ID or deprecated alias for the intent branch ref.
  - Ref-shaped `parent_intent_id` on older sub-intent rows: historically ended in `/_` before bare-ID normalisation.

### Required identifiers in relevant events

- `intent_id` (string)  
  Example: `"I-1771890200-bootstrap-metrics"`
- `parent_intent_id` (string or null)  
  Example: `"I-1771890100-project-init"`
- `plan_id` (string)  
  Example: `"P-1771890203-ANA-G3.6F"`
- `execution_id` (string)  
  Example: `"E-1771890204-ANA-G3.6F"`
- `variant_id` (string)  
  Example: `"v3"`
- `sandbox_id` (string)  
  Example: `"S-20260224-0315-2f93"`
- `model` (object) Full "DNA" of the execution engine to enable high-resolution evolutionary analysis.

```json
{
  "identity": {
    "provider": "anthropic",
    "model_id": "claude-sonnet-4.6",
    "version": "2026-02-24",
    "tier": "deep"
  },
  "architecture": {
    "type": "moe", // moe, dense, ssm, hybrid, dit
    "quantisation": "fp16", // null, 4-bit, fp8, etc.
    "parameter_class": "frontier", // small, medium, large, frontier
    "tuning_type": "rlhf" // rlhf, dpo, sft, distilled
  },
  "capabilities": {
    "primary_specialisation": "coding", // coding, reasoning, creative, tool-use
    "reasoning_mode": true, // true if using specific "thinking" / CoT paths
    "long_context_ready": true, // supports 1M+ tokens
    "structured_output": "strict_json", // regex, strict_json, constrained, none
    "safety_governance": "censored" // censored, uncensored, custom_guard
  },
  "modalities": {
    "supported": ["text", "image", "audio", "video"],
    "active_in_session": ["text", "image"], // Which "senses" were used in this turn
    "sensory_premium": 1.25 // Cost multiplier for multimodal use
  },
  "runtime_config": {
    "hosting": "api", // api, local, edge, private_cluster
    "temperature": 0.0,
    "top_p": 1.0,
    "deterministic": true, // true if greedy search/seed used
    "context_window_used": 15000,
    "max_tokens_budget": 4096
  },
  "routing": {
    "routing_reason": "high_novelty_ui_debug", // Why the choice was made
    "routing_policy_version": "v2.1",
    "expected_roi": 0.85, // Predicted value gain vs token cost
    "selection_method": "explicit_manual", // explicit_manual, autonomous_router, human_override
    "assigned_by": "human@user.com" // User or Agent ID who made the choice
  }
}
```

---

## Metric objects

### Predicted metrics (required for plan selection)

- `predicted` (object)
  - `p_success` (number, 0..1)
  - `entropy` (number, >= 0) — predicted ΔS
  - `impact` (number, >= 0) — project-specific scale
  - `learning_value` (number, 0..10)
  - `cost` (number, >= 0) — normalised cost units
  - `ev` (number) — computed EV
  - `lambda` (number, >= 0) — entropy penalty weight
  - `mu` (number, >= 0) — learning value weight
  - `estimator_versions` (object)
    - `p_success` (string)
    - `entropy` (string)
    - `impact` (string)
    - `learning_value` (string)
    - `ev` (string)

### Actual metrics (required after execution)

- `actual` (object)
  - `p_success` (number, 0..1) — typically 0 or 1
  - `entropy` (number, >= 0)
  - `impact` (number, >= 0)
  - `learning_value` (number, 0..10)
  - `cost` (number, >= 0)
  - `measurements` (object) — supporting evidence
    - `files_modified` (integer)
    - `modules_modified` (integer)
    - `lines_added` (integer)
    - `lines_deleted` (integer)
    - `new_dependencies` (integer)
    - `removed_dependencies` (integer)
    - `coverage_delta` (number)
    - `rebase_conflicts` (integer)
    - `tests_passed` (boolean)

### Calibration errors

- `calibration` (object)
  - `p_success_error` (number) — abs(pred - actual)
  - `entropy_error` (number) — normalised or absolute
  - `impact_error` (number)
  - `learning_value_error` (number)

---

## Event types (canonical)

### Intent lifecycle events

#### 1) `intent_created`

Payload:

- `intent_id`
- `parent_intent_id` (nullable)
- `goal` (string)
- `constraints` (object)
  - `entropy_budget` (number)
  - `cost_budget` (number)
  - `time_budget_sec` (number)
  - `trust_required` (string)
- `scope` (object)
  - `allowed_paths` (array of strings)
  - `forbidden_paths` (array of strings)
  - `sandbox_required` (boolean)

```json
{
  "schema_version": "1.0",
  "event_type": "intent_created",
  "ts": "2026-02-24T03:12:45Z",
  "seq": 12,
  "run_id": "R-20260224-0312-8c1d",
  "agent_id": "agent-orchestrator-01",
  "host": {
    "hostname": "runner-01",
    "platform": "linux",
    "repo_root": "/repo"
  },
  "git": {
    "repo": "origin",
    "branch": "I-1771890200-bootstrap-metrics/_",
    "head_sha": "abc123",
    "dirty": false
  },
  "payload": {
    "intent_id": "I-1771890200-bootstrap-metrics",
    "parent_intent_id": null,
    "goal": "Bootstrap naive metrics estimators and ledger logging.",
    "constraints": {
      "entropy_budget": 80,
      "cost_budget": 400,
      "time_budget_sec": 7200,
      "trust_required": "human"
    },
    "scope": {
      "allowed_paths": ["holon/"],
      "forbidden_paths": ["holon/core/invariants.py"],
      "sandbox_required": true
    }
  }
}
```

#### 2) `intent_state_changed`

Payload:

- `intent_id`
- `from_state` (string)
- `to_state` (string)
- `reason` (string)

States (suggested): `proposed`, `planning`, `ready`, `executing`, `rebasing`, `testing`, `complete`, `merged`,
`promoted`, `abandoned`

#### 3) `intent_abandoned`

Payload:

- `intent_id`
- `reason` (string)
- `blocking_issue` (string, optional)

---

### Planning and plan selection events

#### 4) `plan_variant_created`

Payload:

- `intent_id`
- `plan_id`
- `variant_id`
- `plan_graph` (object) — structured steps and dependencies
- `predicted` (object) — predicted metrics (see above)
- `model` (object) — routing decision used to generate the plan (planner model)

#### 5) `plan_variant_scored`

Payload:

- `intent_id`
- `plan_id`
- `variant_id`
- `score_breakdown` (object)
  - `p_success_components` (object)
  - `entropy_components` (object)
  - `impact_components` (object)
  - `cost_components` (object)
- `predicted` (object)

#### 6) `planning_converged`

Payload:

- `intent_id`
- `variants_considered` (array of `plan_id`)
- `winner_plan_id` (string)
- `reason` (string) — e.g., `ev_plateau`, `dominant_plan`, `budget_exhausted`
- `planning_cost_total` (number)

#### 7) `plan_selected`

Payload:

- `intent_id`
- `plan_id`
- `variant_id`
- `predicted` (object)
- `selection_reason` (string) — usually “highest EV under constraints”

---

### Routing events

#### 8) `model_routed`

Payload:

- `intent_id`
- `plan_id`
- `task_kind` (string) — e.g., `planning`, `coding`, `review`, `tests`
- `model` (object)
- `signals` (object)
  - `novelty` (number)
  - `complexity` (number)
  - `predicted_entropy` (number)
  - `expected_cost` (number)
- `routing_policy_version` (string)

---

### Execution events

#### 9) `sandbox_created`

Payload:

- `intent_id`
- `sandbox_id`
- `sandbox_type` (string) — e.g., `docker`, `venv`, `nix`
- `base_image` (string, optional)
- `isolation_guarantees` (array of strings)

#### 10) `execution_started`

Payload:

- `intent_id`
- `plan_id`
- `sandbox_id`
- `entrypoint` (string)
- `predicted` (object)

#### 11) `tool_call`

Payload:

- `intent_id`
- `plan_id`
- `tool_name` (string) — e.g., `git`, `pytest`, `python`, `bash`
- `command` (string)
- `exit_code` (integer)
- `stdout_trunc` (string)
- `stderr_trunc` (string)
- `duration_ms` (integer)

#### 12) `git_rebase_started`

Payload:

- `intent_id`
- `branch` (string)
- `parent_branch` (string)
- `parent_head_sha` (string)

#### 13) `git_rebase_completed`

Payload:

- `intent_id`
- `branch` (string)
- `status` (string) — `success` or `conflict`
- `conflict_files` (array of strings)
- `duration_ms` (integer)

#### 14) `git_merge_attempted`

Payload:

- `intent_id`
- `from_branch` (string)
- `to_branch` (string)
- `status` (string) — `success` or `failed`
- `merge_sha` (string, optional)
- `failure_reason` (string, optional)

#### 15) `execution_completed`

Payload:

- `intent_id`
- `plan_id`
- `sandbox_id`
- `status` (string) — `success` or `failure`
- `failure_reason` (string, optional)
- `artifacts` (array of objects)
  - `kind` (string) — `diff`, `report`, `log`, `test_results`
  - `path` (string)
  - `sha256` (string, optional)
- `actual` (object) — actual metrics (see above)
- `calibration` (object)

---

### Promotion and human review events

#### 16) `human_review_requested`

Payload:

- `intent_id`
- `branch` (string)
- `review_kind` (string) — `promotion`, `governance`, `estimator_change`
- `summary` (string)
- `diff_range` (object)
  - `from_sha` (string)
  - `to_sha` (string)

#### 17) `human_review_decision`

Payload:

- `intent_id`
- `review_kind` (string)
- `reviewer` (string)
- `decision` (string) — `approved` or `rejected`
- `notes` (string)

#### 18) `intent_promoted_to_main`

Payload:

- `intent_id`
- `from_branch` (string)
- `to_branch` (string) — usually `main`
- `merge_sha` (string)
- `release_tag` (string, optional)

---

### Governance and estimator evolution events

#### 19) `estimator_proposed`

Payload:

- `estimator_name` (string) — e.g., `p_success`
- `new_version` (string) — e.g., `p_success_v2`
- `based_on_version` (string)
- `proposal_intent_id` (string)
- `evidence` (object)
  - `backtest_window` (string)
  - `calibration_improvement` (number)
  - `failure_cases` (array)
- `human_approval_required` (boolean)

#### 20) `estimator_approved`

Payload:

- `estimator_name`
- `approved_version`
- `reviewer`
- `decision_ts`

#### 21) `policy_changed`

Payload:

- `policy_name` (string) — e.g., `routing`, `convergence`, `trust`
- `from_version` (string)
- `to_version` (string)
- `change_intent_id` (string)
- `summary` (string)
- `human_approved` (boolean)

---

## Required event relationships (consistency rules)

These are invariants that validators should enforce:

1. Every `intent_created` must precede any other event referencing that `intent_id`.
2. Every `plan_selected` must reference an existing `plan_variant_created`.
3. Every `execution_started` must reference a `plan_selected`.
4. Every `execution_completed` must follow `execution_started`.
5. Every merge attempt must be recorded (`git_merge_attempted`), regardless of success.
6. Every rebase attempt must be recorded (`git_rebase_started` + `git_rebase_completed`).
7. If `execution_completed.status == "success"`, then `actual.p_success` must be `1.0`.
8. Metric ranges must hold:
   - `0 <= predicted.p_success <= 1`
   - `0 <= predicted.learning_value <= 10`
   - `predicted.entropy >= 0`
   - `actual.entropy >= 0`
9. If a sub-intent merges, the target must be its deciding node's branch (no merges to `main` from sub-intents);
   historic rows are never rewritten.

---

## Minimal viable ledger (MVL) schema subset

To start, Holon can operate with a minimal event set:

- `intent_created`
- `plan_variant_created`
- `plan_selected`
- `execution_started`
- `execution_completed`
- `git_rebase_started`
- `git_rebase_completed`
- `git_merge_attempted`

Everything else can be layered later.

### Sandbox Executor Ledgers

The sandbox executor logs planning events in `plans.jsonl` and execution events in `executions.jsonl`.

#### Plan Selection Ledger (`plans.jsonl`)

Appended when a plan is proposed by the planner:

- `plan_id`: Unique identifier for the plan.
- `intent_branch`: The branch the plan nests under: the intent branch, or for a sub-intent the parent plan branch.
- `agent`: The active agent name (e.g. `antigravity-agent`).
- `agent_version`: The resolved version string of the agent CLI.
- `model`: The model used for generation.
- `p_success`, `entropy`, `impact`, `cost`, `learning_value`, `ev`: Numerical metrics.
- `created_at`: Creation timestamp.
- `plan_file`: Relative path to the plan markdown file.
- `status`: Plan status (e.g. `proposed`).
- `entropy_budget`: Resolved budget shown to the planning agent and enforced by the executor (number, `>= 0`; the intent
  row's `entropy_budget`, else `DEFAULT_ENTROPY_BUDGET` `15.0`); optional on old rows (see stage matrix).
- `touch_set`: The declared touch set (`{path, symbols?}` list, `null` without one); see [touch_set.md](touch_set.md).
- `decomposition_decision`, `sub_intents` (only when `decomposed`): the recorded decision (see the plan row
  decomposition decision paragraph under the stage matrix); optional on historic rows.
- `ledger_revision`: _(Optional; a row without it is revision `1`)_ the highest revision of the plan plus one, on a row
  that supersedes an earlier one: a re-plan of a sub-intent, which keeps its branch and `plan_id`, a flow back-fill or a
  correction. Readers take the highest `ledger_revision`, then the latest `created_at`.
- `decision_recorded_by: "flow"`: _(Only on the flow's superseding back-fill row)_ see the stage matrix.
- `corrects_revision`, `correction_reason`, `corrected_by`: _(Only on a plans correction row)_ the superseded revision,
  why it was wrong and who appended the correction; see the plans correction row above.
- `scope_expansion`, `scope_widening`, `correction_recorded_by`: Stage 4 widening row; see [touch_set.md](touch_set.md).

#### Execution Ledger (`executions.jsonl`)

The execution ledger contains summary, action and admission override entries, discriminated by `entry_type`:

##### 1. Summary Records (`"entry_type": "summary"`)

Appended when a plan execution begins, completes, fails, decomposes into sub-intents, or is rejected as over budget:

- `entry_type`: Always `"summary"` (defaults to `"summary"` for backward compatibility if omitted).
- `execution_id`: Unique identifier for the execution record.
- `plan_branch`: Branch of the plan being executed.
- `agent`: The active agent name.
- `agent_version`: The resolved version string of the agent CLI.
- `model`: The model used for execution.
- `status`: Execution status (e.g. `success`, `approved`, `failure`, `failed`, `decomposed`, `over_budget`). Readers
  treat `failure` and `failed` alike, and `approved` or legacy `halted_for_human` as converged; empty-diff guard rows
  use `failed`. `over_budget` means the plan entropy exceeded its entropy budget and the plan lists no sub-intent list,
  so the agent was not run. `sync_conflict` means the pre-push merge of the target branch hit a conflict in a file other
  than a ledger: the merge was aborted, the execution branch keeps only the executor's own commits (a fast-forward of
  the plan branch) and is published. It is a superseding row (higher `ledger_revision`) that repeats the row it
  replaces, and the execute stage treats it as resumable, not as a failure.
- `conflicted_paths`: _(Only on `sync_conflict` rows)_ The paths that conflicted with the target branch.
- `summary`: Description of execution outcome (only for terminal states).
- `failure_reason`: _(Optional)_ Machine-readable cause of a guard failure: `empty_diff` (the execution changed nothing
  outside `holon-knowledge/ledger/`, `plans/` and `executions/` relative to its plan branch), `diff_unverified` (that
  diff could not be computed; the guard fails closed), `touch_set_violation` or `touch_set_widening_excluded`.
- `scope_widening`: _(Optional)_ the files widened to on a `touch_set_violation` row; see [touch_set.md](touch_set.md).
- `execution_file`: _(Deprecated / Omitted for new records)_ Historical relative path to execution markdown file.
- `agent_output_truncated`: Boolean flag indicating if captured agent logs exceeded byte budget and were truncated.
- `agent_output_bytes`: Byte length of captured (and potentially truncated/sanitised) agent output payload.
- `ledger_revision`: Integer revision number (defaults to `1` on creation).
- `execution_notes`: Relative path of the execution notes artefact the agent was asked to write
  (`executions/{execution_id}.md`). Execution notes are flow metadata, so the empty-diff guard, calibration and the
  review stage never count them as changed code (one shared list: `git.EMPTY_DIFF_EXCLUDES`, which
  `git.METADATA_PATH_PREFIXES` extends).
- `execution_notes_valid`: Boolean; `true` when the notes exist and are usable. Validation is report-only: `false` never
  discards the code changes, and when the agent wrote no notes only the output size (`agent_output_bytes`) is recorded.
- `elapsed_seconds`: Execute-stage wall-clock seconds used when the executor container wrote the summary (one decimal).
- `budget_seconds`: The execute stage's wall-clock ceiling in force for the executor, in seconds (the handed-down
  remaining stage time when the host set `HOLON_STAGE_BUDGET_SECONDS`; see [Turn and Stage Budgets](budgets.md)), or
  `null` when the execute stage is unlimited.
- `budget`: _(Only when the execute stage is unlimited)_ The string `"unlimited"`, next to `budget_seconds: null`. The
  flow's checkpointed stage result carries the same marker in its payload as `stage_budget: "unlimited"`.
- `entropy`: _(Only on `decomposed` and `over_budget` rows)_ The plan entropy compared against the budget.
- `entropy_budget`: _(Only on `decomposed` and `over_budget` rows)_ The resolved entropy budget the plan was judged
  against (plan row, then intent row, then `DEFAULT_ENTROPY_BUDGET`).
- `plan_decision`: _(Only on `decomposed` rows)_ A reference to the plan row's recorded decision: `plan_id`,
  `plan_branch`, `decision` (`"decomposed"`) and `sub_intent_count`. The list itself lives only on the plan row.
- `plan_branch`, `children`, `integrated`: _(Only on the superseding `decomposed` row Stage 3 itself, not the executor,
  appends after the plan branch is integrated into the execution branch; `ledger_revision` is bumped and
  `test_pass_rate` dropped)_ The plan branch the children were merged into, one
  `{slug, intent_branch, execution_branch, pr_number, pr_url, merge_commit}` entry per child, and `integrated: true`.
  Calibration scores such a row as a success. See [Git Flow](git_flow.md#flow-equivalence-guarantee) (Stage 3, the
  combined PR) for when it is written.
- `test_pass_rate`, `tests_passed`, `tests_failed`, `tests_errored`, `test_exit_code`, `test_run_error`, `test_source`:
  _(Optional; only on the executor's own `success` summary row)_ The executor runs `uv run task test` after the agent's
  turn and before the execution commit, and records the result. `test_pass_rate` is
  `passed / (passed + failed + errored)` from the pytest summary line, in `[0, 1]`, and `tests_passed`, `tests_failed`
  and `tests_errored` are those counts. `test_exit_code` is the exit code of the test task (separate from `exit_code`,
  which is the agent's). `test_source` is `"stage_3"`. A run that cannot execute the tests (`uv` missing, a timeout, no
  parsable pytest summary, or no tests collected) records `test_pass_rate: null`, null counts and a redacted
  `test_run_error`, never a pass. `null` always means "not measured": a rate below `1.0`, or a non-zero `test_exit_code`
  on a completed run, is a failed test result, and a rate of `1.0` is only ever read as a pass with an exit code of `0`.
  Rows that are not a successful executed run (decomposition, over budget, failed, empty diff) carry none of these keys,
  and a superseding row drops them all. Old readers ignore the keys. The review loop's own `test_source` values (`"ci"`,
  `"ci_head"`, `"resolver_evidence"`, `"stage_3"`, `"review_local"`) go to the review evidence, not this row.
- `self_check_hits_found`, `self_check_hits_remaining`, `self_check_seconds`: _(Optional; only on the executor's own
  `success` summary row)_ The Stage 3 self-check's advisory results, which never change `status`: the hits before the
  single repair turn, the hits after the one re-check (`0` without a hit, when no turn starts), and the wall-clock
  seconds of both, the turn included (one decimal). Unlike the test keys above, a superseding row repeats all three. A
  base test file that the self-check could not run or had to stop (its 600 seconds budget was used, its temporary copy
  had no free place, or impacted test discovery found more importing files than its limit) counts as a hit.
- `self_check_errors`: _(Optional; only on the executor's own `success` summary row)_ The number of self-check steps
  that could not run, summed over the check and the one re-check. It is `0` on a clean run; a value of `1` or more means
  the hit counts above are incomplete. It never changes `status`, and a superseding row repeats it like the other
  self-check keys. Old readers ignore it.
- `criterion_proof_checked`, `criterion_proof_proven`, `criterion_proof_unproven`, `criterion_proof_not_measured`,
  `criterion_proof_runs`, `criterion_proof_seconds`: _(Optional; only on the executor's own `success` summary row when
  the intent has criteria requiring proof)_ Advisory results of the Stage 3 acceptance-criterion proof check, which
  never change `status`: the number of checked and proven criteria, lists of `{criterion, reason}` objects for still
  unproven criteria and (when non-empty) unmeasured target-branch checks, plus the count and total seconds of extra
  proof test runs. Each extra proof run is also appended to `test_runs` with `source` set to `"criterion_proof_head"` or
  `"criterion_proof_base"`. Omitted when an intent has no criteria needing proof. Old readers ignore these keys.
- `sub_intents`: _(Historic `decomposed` rows only)_ The plan's sub-intent list as the executor once copied it, each
  `{slug, description, goal}`. New rows never carry it and the flow no longer reads it.
- `created_at`: Creation timestamp.

**Reader Contract for Superseding Rows:** When a ledger row is superseded (e.g. `ledger_revision >= 2` due to
post-execution verification or git recovery failures), the superseding row must repeat all authoritative fields that
readers should rely on (including `agent_output_truncated` and `agent_output_bytes`). Readers must select the row with
the highest `ledger_revision` for a given `execution_id` without needing to merge fields backwards.

Stage 5 calibration orders a plan's summary rows by flow order instead: the parsed `created_at` instant first (`+00:00`
and `Z` both read as UTC; a missing or unparseable value sorts earliest), `ledger_revision` only to break a tie at the
same instant, then ledger line order. Its final row is the last one in that order. A `sync_conflict` row that a later
converged, zero-exit row follows counts as a resolved conflict, not a failure; a final `sync_conflict` row stays
unresolved. See `apps/sandbox-executor/src/sandbox_executor/calibration_outcome.py`.

**Empty-diff guard rows:** An execution whose branch has no changes outside `holon-knowledge/ledger/`, `plans/` and
`executions/` relative to its plan branch is never recorded as `success` and never carries `test_pass_rate`. The
executor entrypoint (`holon execute`) writes such a run directly as `status: "failed"` with
`failure_reason: "empty_diff"`. If `holon flow` finds an empty execution whose newest summary row has any status other
than `failed`, `failure`, `decomposed` or `over_budget` (in practice `success`), it appends a superseding row (same
`execution_id`, higher `ledger_revision`, every authoritative field repeated, `test_pass_rate` dropped).

##### 2. Discrete Action Records (`"entry_type": "action"`)

Appended as fine-grained, discrete execution actions occur during a plan run (code modifications, doc updates,
config/env changes, command executions, test runs, git mutations):

- `entry_type`: Always `"action"`.
- `action_id`: Unique identifier for the action (e.g. `ACT-{timestamp}-{suffix}`).
- `execution_id`: Identifier associating the action with the parent execution.
- `parent_action_id`: Optional parent action ID if nested under another action.
- `event_type`: Type of event (e.g. `code_modification`, `doc_update`, `config_change`, `command_execution`, `test_run`,
  `git_mutation`).
- `action`: Concise description of the operation.
- `category`: Classification category (`code`, `doc`, `config`, `test`, `build`, `dependency`, `budget`).
- `labels`: List of searchable tags/labels (e.g. `["refactor", "ci", "core"]`). Ingestion also supports comma-separated
  strings (e.g. `"refactor, ci"`), which are automatically normalised to arrays.
- `target`: Target path, command name, or artifact.
- `outcome`: Outcome status (`success`, `failure`, `reverted`, `blocked`).
- `error_context`: Optional error message or stderr excerpt if the action failed.
- `mistake_category`: Optional mistake category or lesson learned for evolutionary adaptation.
- `action_origin`: Provenance origin (`initial_implementation`, `pr_review`, `ci_fix`, `calibration`, `operator`).
  Defaults to `initial_implementation`.
- `created_at`: Creation timestamp (ISO 8601 UTC).

###### Budget Breach Actions (`ACT-BUDGET`)

When a runner turn breaches its turn, stall or stage budget and no resume turn recovers the artefact, exactly one action
is appended (see [Turn and Stage Budgets](budgets.md)). A resume turn is attempted only when the salvaged artefact is
incomplete, meaning not usable or missing a required section, and the stage has time left. The executor appends the
action whenever the implementation turn breached, since its notes-only resume cannot finish the code. The action's
fields:

- `action_id`: `ACT-BUDGET-{timestamp}-{suffix}`; `event_type`: `budget_breach`; `category`: `budget`; `outcome`:
  `failure`.
- `stage`: Stage that was running (`plan`, `execute`).
- `budget_name`: Budget that fired (`turn`, `stall`, `stage`).
- `budget_seconds`: Limit of that budget, in seconds.
- `elapsed_seconds`: Seconds elapsed against that budget when it fired.

These four fields are present only on budget actions; other action records keep their existing shape. On an `ACT-BUDGET`
action `elapsed_seconds` and `budget_seconds` describe the budget that **fired** (`budget_name`, which may be a turn or
stall budget), whereas the same-named fields on an execution summary row always describe the execute **stage** budget
and the time used against it, whether or not anything fired. Example (standard fields such as `action_origin` and
`created_at` omitted):

```json
{
  "entry_type": "action",
  "action_id": "ACT-BUDGET-1792790000-1a2b3c4d",
  "execution_id": "P-1792790000-PIA-Q",
  "event_type": "budget_breach",
  "action": "plan stage stopped: turn budget exceeded and resume did not recover",
  "category": "budget",
  "target": "plans/I-1792789990-budget/P-1792790000-PIA-Q.md",
  "outcome": "failure",
  "labels": ["budget", "plan", "turn"],
  "error_context": "plan turn budget of 3600 s exceeded after 3600.4 s; stage elapsed 3612.0 s",
  "stage": "plan",
  "budget_name": "turn",
  "budget_seconds": 3600.0,
  "elapsed_seconds": 3600.4
}
```

###### PR Review Provenance & Review Criticality

When actions originate from pull request reviews (`action_origin == "pr_review"`), provenance fields track the review:

- `review_severity`: Severity of finding (`critical`, `important`, `nit`).
- `review_iteration`: Integer iteration or review round (>= 1).
- `review_finding_ids`: List of review finding identifiers addressed by this action.
- `review_disposition`: Disposition of finding (`applied`, `rejected`), or null on an `ACT-RES` row for a finding left
  open when the review loop ended (action text `left open (no evidenced adjudication)`, outcome `failure`); see
  [Review consensus](review_consensus.md).
- `rejection_reason`: Justification if review suggestion was rejected: `not diff-grounded`, `inaccurate`,
  `out of scope`, `conflicting with a higher-severity finding`, `no-convergence` (set by the loop's convergence guard)
  or `unspecified` (no recognised reason given); see [Review consensus](review_consensus.md).
- `introduced_by_action_id`: Action ID that originally introduced the issue being resolved.

###### Resolver Commit Trailers

When committing fixes, agents and operators include standardised commit trailers that record provenance in git history:

- `Action-Origin`: Origin category (e.g. `pr_review`, `ci_fix`).
- `Review-Severity`: Severity level (`critical`, `important`, `nit`).
- `Review-Iteration`: Round number (`1`, `2`, ...).
- `Review-Finding-Ids`: Comma-separated list of finding IDs.
- `Review-Disposition`: Outcome disposition (`applied`, `rejected`).
- `Rejection-Reason`: Optional reason for rejection.
- `Introduced-By-Action-Id`: Causative action ID when linking defects to initial implementation.

Example commit message:

```text
fix: resolve null check exception in flow runner

Action-Origin: pr_review
Review-Severity: critical
Review-Iteration: 2
Review-Finding-Ids: FIND-001, FIND-002
Review-Disposition: applied
Introduced-By-Action-Id: ACT-1791839487-a1b2c3d4
```

##### CLI Query Interface (`holon ledger query`)

The execution ledger can be queried and filtered via `holon ledger query`:

```bash
# Query recent actions in formatted table view
holon ledger query --entry-type action --limit 20

# Query failed actions in JSON format
holon ledger query --outcome failure --json

# Query review fixes for critical findings
holon ledger query --origin pr_review --review-severity critical

# Search for specific keywords across errors and action summaries
holon ledger query --query "git recovery"
```

---

## Validation and tooling: Config-Driven Schemas

The ledger is validated against schemas defined in `holon-config/schemas/ledger.json`. This ensures that all events
appended to the ledger conform to the required structure and business rules.

### Ledger validator

A validator should:

- Load the current schema from `holon-config/schemas/ledger.json`.
- Enforce envelope presence.
- Enforce schema version compatibility.
- Enforce range constraints (e.g., `p_success` between 0 and 1).
- Enforce event relationship constraints (ordering and references).
- Report anomalies as events (`ledger_validation_error`) rather than mutating history.

### Query patterns

Common queries:

- calibration per agent/model over last N executions
- routing ROI by model tier for given entropy bands
- top failure modes for intents of a given type
- mean entropy vs predicted entropy by estimator version
- conflict rates by repo area / module

---

## Related documents

- [`metrics.md`](metrics.md) — definitions for predicted/actual metrics
- [`git_flow.md`](git_flow.md) — rebase + merge constraints reflected in events
- [`architecture.md`](architecture.md) — how ledger fits into the system
- [`naming_conventions.md`](naming_conventions.md) — intent_id and plan_id formats
