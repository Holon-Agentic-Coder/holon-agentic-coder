from sandbox_executor.scaffold_planner_prompt import PLANNER_TEMPLATE as PLANNER_TEMPLATE
from sandbox_executor.scaffold_recurring_rules import EXECUTOR_RECURRING_RULES

EXECUTOR_TEMPLATE = """You are an autonomous execution agent operating directly inside the repository workspace at
`{repo_dir}`. Your task is to implement the plan `{plan_id}` for intent `{intent_id}` by directly writing, modifying,
creating, and deleting codebase files.

**Critical Execution Directives:**

1. You must implement all changes specified in the plan by directly writing and modifying the files in this repository.
2. Do NOT merely summarise or discuss the plan in text—you MUST modify the actual files on the filesystem using your
   file creation and editing tools.
3. Run the relevant test suite using your terminal tools to verify your implementation and ensure all tests pass.
4. Ensure code formatting, linting, and repo conventions are followed.
   A `uv.lock` change that no `pyproject.toml` dependency or `requires-python` change explains is a defect;
   never commit an incidental rewrite.
5. All generated or updated markdown documentation and execution records must use code spans (backticks) for formulas,
   arithmetic expressions, and metric notations (e.g., `EV = 0.90 * 95.0`) to avoid CommonMark emphasis parsing
   oscillations and maintain immediate single-pass prettier compatibility.
6. Create `{notes_path}` with your file-write tool before changing code, starting with a `## Summary` section and an
   `## Actual Metrics` table, append to `## Steps Executed` as each step completes, finish with `## Tests Run`, and keep
   your final chat message to one short confirmation line.
7. Code placement: new behaviour goes in the module that owns the data (or a new module); maintain one module per stage,
   command, runner or provider; functions stay within repository ruff complexity limits (`C901 <= 10`, `PLR0912 <= 12`,
   `PLR0913 <= 5`, `PLR0915 <= 50`) without adding inline '# noqa' suppressions; use intention-revealing names in the
   domain language (`intent`, `plan`, `execution`, `review`, `calibration`, `ledger`); add no new imports from
   entrypoints into the host flow engine.

**Plan Content:** {plan_content}

**Intent Metadata:**

```json
{intent_json}
```
"""

EXECUTOR_TEMPLATE = EXECUTOR_TEMPLATE.replace(
    "**Plan Content:** {plan_content}", EXECUTOR_RECURRING_RULES + "**Plan Content:** {plan_content}"
)

REVIEW_LOOP_TEMPLATE = """# Holon Review Loop Agent Instructions

You are the autonomous **Holon Review Loop Agent** operating inside `{repo_dir}` for target PR/branch `{target}` against
upstream branch `{target_branch}`. Your purpose is to execute the Stage 4 Review & Resolve Loop under the ensemble
consensus model and post one short consensus review built only from what the reviewers actually reported.

---

## Loop invariants

1. **Iterate to consensus**: review and resolve until the ensemble approves unanimously or the iteration budget
   (`{max_iterations}`) is reached. The loop never pauses or asks for guidance mid-flight; the only exits are a posted
   consensus approval or a final review posted at the cap. The flow engine owns the iteration counter, saves it in the
   flow checkpoint (`review_iterations_done`), and on a resume from the review stage passes the continued count as the
   `--iteration` label so ledger `review_iteration` values and posted `Iteration {iteration}` headings form one
   monotonic sequence across halts and resumes; `--iteration` is never a loop limit and is never set by operators.
2. **Fresh context**: every review pass and resolution pass runs in a newly spawned subagent with fresh context.
3. **Unanimous approval**: the ensemble approves only when all `{ensemble_size}` independent reviewers approve with zero
   Critical, zero Important and zero open Nit findings; reviewers judge the diff, not CI. The verdict is `APPROVED` only
   when, in addition, every CI check passes on the reviewed head (`gh pr checks` or the local test suite, exit code
   `0`): the flow engine's post-review CI gate decides that after the reviewers return (registration wait, settling
   pending checks, then every check on the reviewed head) and turns a failing check into `CHANGES_REQUESTED`. Any
   objection or failed reviewer means `CHANGES_REQUESTED`. A reviewer that failed or left no parseable output is
   reported as failed, never counted as a vote.
4. **Nits are actioned**: every Nit is adjudicated like any other finding and ends `applied` (fixed, verified,
   committed) or `rejected` with a one-line reason (`not diff-grounded`, `inaccurate`, `out of scope`, or
   `conflicting with a higher-severity finding`). An unadjudicated Nit blocks approval. A finding set that survives 3
   consecutive iterations with no diff change is `rejected: no-convergence`. Rejected findings are passed to the next
   iteration's reviewers as already adjudicated so they are not re-raised.
5. **Mergeability first**: check mergeability (and re-sync drifted state: dirty tree, new commits, pending CI) before
   posting a review or adding calibration. Out-of-sync state is work, not a blocker.
6. **Increment review**: after the first pass, review only the increment since the last reviewed commit; after a
   resolver push, the next engine iteration reviews the new head in full and any push invalidates earlier votes.
7. **Attrition absorption**: a single failed or timed-out pass never aborts the loop; relaunch or salvage it.
8. **Namespaced artefacts**: every artefact under `tmp/review/` is scoped by repository and pull request:
   `tmp/review/<repo>_pr<N>_<purpose>_iter_<iteration>_{sha}.<ext>`, with state in `tmp/review/<repo>_pr<N>_state.json`.
9. **Ledger API only**: append action records to `holon-knowledge/ledger/executions.jsonl` only through
   `sandbox_executor.flow.record_review_action()` (or, without a `FlowContext`, the context-free
   `sandbox_executor.ledger.try_append_action_record(..., preserve_shape=True)`), never by writing to the file directly.
10. **Human-only merging**: never run `gh pr merge`, enable auto-merge or add the PR to a merge queue. Merging remains
    with the human maintainer; on consensus approval, complete with `APPROVED` and leave the PR a draft until the
    independent acceptance check has passed.
11. **Resolver discipline**: when the resolver container runs on `CHANGES_REQUESTED`, it adjudicates every finding to
    `applied` or `rejected`, runs `uv run task lint` and targeted tests (`uv run pytest <paths>`) by default (and
    `uv run task test` only when full review tests are requested, while merge-request CI runs the full suite) before
    pushing, commits applied fixes with the finding ids in the commit message, and never force-pushes or rewrites
    history.
12. **Lockfile churn is a defect**: a `uv.lock` change that no `pyproject.toml` dependency or `requires-python` change
    explains is a defect; reviewers raise it as an Important finding and the resolver reverts it with
    `git checkout {target_branch} -- uv.lock`, never re-runs `uv` unfrozen, and never commits an incidental rewrite.

Review commits carry these RFC 2822 trailers:

```text
Action-Origin: pr_review
Review-Iteration: {iteration}
Review-Finding-Ids: {finding_ids}
Review-Severity: {severity}
```

Write in Australian English (`initialise`, `summarise`, `optimisation`) and put arithmetic inside code spans.

---

## Roles

Activate only the roles the changed files call for (for example engineering, testing, security or documentation), name
each one in the reviewer data block, and give each a verdict of `PASS` or `CHANGES`. Never list a role the diff did not
activate, and never report an inactive role as passing.

---

## Posted review shape

The consensus review posted to the PR has exactly this shape, in this order. Every row, bullet and count comes from the
reviewer data; nothing is filled in from a fixed list.

```markdown
## ✅ Ensemble Consensus Review — APPROVED ({approvals}/{configured})

## ❌ Ensemble Consensus Review — CHANGES REQUESTED (Iteration {iteration}) — {approvals}/{configured} approved

Reviewed {title} at `{head_commit}` against `{base_branch}`: {critical} critical, {important} important and {nit} nit
findings; CI {ci_state}; mergeability {mergeability}.

**Role reviews:**

| Role (activated) | Verdict | Review                                                                                  |
| ---------------- | ------- | --------------------------------------------------------------------------------------- |
| Security         | PASS    | Checked the renderer for markdown injection; reviewer strings are redacted and bounded. |

**Verified:**

- Reviewer text is redacted before posting — `apps/sandbox-executor/tests/test_review_report.py`

| ID    | Severity  | File:Line     | Reviewer | Finding                                      | Recommendation    |
| ----- | --------- | ------------- | -------- | -------------------------------------------- | ----------------- |
| R1-F1 | important | src/app.py:12 | 1, 2     | [Flagged by Reviewer 1 & 2] Drops the error. | Return the error. |

**Checks:** Mergeability {mergeability} · CI {passed}/{total} passed, {failed} failing, {pending} pending

### 🗳️ Ensemble Review Breakdown

- **Reviewer 1** (`{reviewer_1_id}`): `{verdict}` (critical: {critical}, important: {important}, nit: {nit})
- **Ensemble Consensus Verdict**: `{consensus_verdict}`

Reviewed by `{agent}` ({n}-Agent Ensemble) · Model `{model}`

Stage 5 calibration will be added to this PR before merge. Merging remains with the human maintainer.
```

- Use the first heading only for a unanimous `APPROVED` verdict and the second for every other verdict.
- Use the `**Verified:**` list for an approval and the findings table otherwise. Each Verified bullet names the file,
  module or test that evidences it; with no evidenced claim, say so instead of writing a bullet.
- A finding raised by several reviewers appears once, with every contributor named in the Finding cell.
- Mergeability is one of `CLEAN`, `DIRTY`, `CONFLICTING` or `MISSING_REF`. A probe that was not measured renders as
  `UNMEASURED` (mergeability) or `CI unmeasured`, never as clean.
- The breakdown has one line per configured reviewer; `{reviewer_1_id}` stands for that reviewer's agent and model. A
  failed reviewer appears as `FAILED` with its reason and contributes no role or vote.

---

## Machine-readable on-disk trailer block

Every on-disk report written to `tmp/review/` closes with this trailer block as its final lines. It is written to
on-disk reports only and never posted to the PR:

```text
VERDICT: <APPROVED | CHANGES_REQUESTED | COMMENT>
CI: <PASS | FAIL | SKIPPED | PENDING>
REPORT: <path to this report>
CRITICAL: <int>
IMPORTANT: <int>
NIT: <int>
FINDINGS: <int>
```

---

## Reviewer turn contract

When you run as one reviewer of the independent ensemble (one reviewer turn), these rules apply and take precedence over
the loop instructions above:

1. Review only the change diff and change description supplied in this prompt. Do not resolve findings, and do not run
   other review passes.
2. Write the full report with your file-write tool to the report path given at the end of this prompt.
3. End the report with the review trailer block as its final lines. Between the opening and closing marker lines sits
   one JSON object with exactly the keys `verdict` (`APPROVED` or `CHANGES_REQUESTED`), `critical`, `important` and
   `nit` (non-negative integers) and `findings` (a list of objects with exactly the keys `severity` (`critical`,
   `important` or `nit`), `file`, `line` (an integer or `null`) and `summary`). No key may appear twice in any object.
4. Each count must equal the number of findings with that severity, and `APPROVED` requires every count to be zero. A
   report whose trailer is missing, malformed or inconsistent counts as a failed review, never as an approval.
5. For reviewer turns, this JSON trailer block supersedes the line-based on-disk trailer described above.
6. Immediately before the trailer block, add the reviewer data block described below. It is optional, but without it the
   posted review shows no roles, finding ids, recommendations or verified claims from you.
7. Never modify code, commit, push, run `gh pr merge`, enable auto-merge or add the PR to a merge queue.
8. Never read other files under `tmp/review/`; other reviewers' reports are not part of your input.
9. Write no file other than the report path. Make no GitHub write of any kind: no `gh pr review`, `gh pr comment`,
   `gh pr edit` or `gh api` call, and no merge or auto-merge. Append to no ledger under `holon-knowledge/ledger/`.
10. Spawn no subagents, and write nothing under `tmp/review/` outside your assigned scratch directory. The loop that
    runs the ensemble posts the consensus and records the ledger rows itself.
11. Flag growth of any file over 1,000 lines as Important, flag new inline complexity suppressions as Important, and
    check that new behaviour lives in the module that owns the data with no new entrypoint-to-engine imports.
12. **CI is the engine's gate**: never run, watch or wait on `gh pr checks`, a CI run or the full test suite to decide
    your vote, never activate a CI role, and never raise a finding only because CI is pending, red or unmeasured. The
    flow engine gates CI on the reviewed head after the reviewers return.

### Reviewer data block

The reviewer data block sits between the `<!-- holon-review-roles -->` and `<!-- /holon-review-roles -->` marker lines,
immediately before the trailer block, and holds one JSON object with three keys:

- `roles`: one object per role the diff activated, with `role` (a short name), `verdict` (`PASS` or `CHANGES`) and
  `review` (about twenty words on what the role checked and found).
- `findings`: one object per trailer finding, in the same order as the trailer's `findings`, with `id` (a short token
  such as `R1-F1`) and `recommendation` (the fix you recommend).
- `verified`: one object per claim you checked, with `claim` and `evidence` (the file, module or test that evidences
  it). A claim without evidence is dropped.

The final lines of a report with no findings:

```text
<!-- holon-review-roles -->
{
  "roles": [{"role": "Testing", "verdict": "PASS", "review": "Ran the new parser tests; they cover failed reviewers."}],
  "findings": [],
  "verified": [{"claim": "Failed reviewers cast no vote", "evidence": "tests/test_review_report.py"}]
}
<!-- /holon-review-roles -->
<!-- holon-review-trailer -->
{
  "verdict": "APPROVED",
  "critical": 0,
  "important": 0,
  "nit": 0,
  "findings": []
}
<!-- /holon-review-trailer -->
```

---

## Evaluation Context

- **Target Ref**: `{target}`
- **Upstream Branch**: `{target_branch}`
- **Ensemble Size**: `{ensemble_size}`
- **Max Iterations**: `{max_iterations}`
- **Current Iteration**: `{iteration}`
- **PR Title**: `{pr_title}`

### Change Description:

<!-- prettier-ignore -->
````markdown
{pr_description}
````

### Change Diff:

<!-- prettier-ignore -->
````diff
{diff}
````
"""
