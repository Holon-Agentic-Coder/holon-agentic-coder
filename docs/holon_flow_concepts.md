# Holon Flow Concepts

This document is a first-principles reference for the Holon Flow: what it is, how its six phases run, how its branches
are named, where its state is recorded, which commands run it, and where its boundaries lie. It is a map, not the rule
book. The detailed rules live in the documents linked from each section, and where this document and the code disagree,
the code is right.

## 1. What the Holon Flow is

The Holon Flow is the lifecycle that turns one described change into a reviewed pull request. It rests on four ideas.

### Fractal intent evolution

An intent is a unit of desired change: a goal, its constraints and its acceptance criteria. A plan may split an intent
into sub-intents. Each sub-intent is an intent again and runs the same lifecycle, on a branch nested under the plan that
listed it. A large change and a small one therefore look the same at every level. Nesting is bounded: a sub-intent may
sit at most `2` levels below the root intent (`MAX_SUB_INTENT_DEPTH` in `budgets.py`). See
[core_concepts.md](core_concepts.md).

### Entropy reduction

Entropy measures the disorder a change adds to the repository. Every plan predicts it as `entropy_pred`. Every intent
has an entropy budget, which is `15.0` by default (`DEFAULT_ENTROPY_BUDGET` in `budgets.py`). A plan over its budget is
not run as one piece: it must be split into sub-intents or planned again as a smaller change. See
[budgets.md](budgets.md).

### Expected-value optimisation

Each plan carries a predicted expected value:

`EV = P(success) * Impact + mu * LearningValue - lambda * Delta_S_intent - Cost`

The weights `lambda` and `mu` are configured in `holon-config/metrics/ev_config.json`. EV ranks competing plans for one
intent. After the work is done, calibration compares the predicted values with the actual ones, so later predictions
improve. See [metrics.md](metrics.md).

### Git as the universal state machine

Phases 1, 2, 3 and 5 each create a branch, phase 4 reviews the execution branch through a pull request, and phase 6 is
the merge of that pull request. The state of any flow can therefore be read from its refs together with the ledgers, and
a failed flow leaves `main` untouched. A checkpoint file, `.holon/flow/checkpoint-<slug>.json` in the target worktree,
lets a stopped run resume. It is a resume aid, not the source of truth. See [git_flow.md](git_flow.md).

## 2. The six lifecycle phases

The engine runs five stages. The sixth phase is a human-only merge that no command performs.

| Phase               | Engine stage | Command             | Branch                         | Ledger             |
| ------------------- | ------------ | ------------------- | ------------------------------ | ------------------ |
| 1. Intent           | `intent`     | `holon intent`      | `I-{timestamp}-{slug}/_`       | `intents.jsonl`    |
| 2. Plan generation  | `plan`       | `holon plan`        | `I-.../P-.../_`                | `plans.jsonl`      |
| 3. Execute          | `execute`    | `holon execute`     | `I-.../P-.../E-.../_`          | `executions.jsonl` |
| 4. PR review loop   | `review`     | `holon review-loop` | the execution branch           | `executions.jsonl` |
| 5. Calibration      | `calibrate`  | `holon calibrate`   | `I-.../P-.../E-.../calibrated` | `executions.jsonl` |
| 6. Human-only merge | none         | none                | pull request into `main`       | none               |

### Phase 1: Intent

`holon intent` reads the intent file, creates the root intent branch from the intent's target branch and appends one row
to `intents.jsonl`. The intent creator runs no model.

### Phase 2: Plan generation

`holon plan` runs the planner agent on a new plan branch, `I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}/_`.
The ticker stands for the planner agent and the model code for its model. The planner agent reads the intent and writes
a Markdown plan. It writes no code. The plan file is
`plans/I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}.md`.

The plan states its predicted metrics: `p_success_pred`, `entropy_pred`, `impact_pred`, `cost_pred`,
`learning_value_pred` and `ev_pred`. The planner appends one row to `plans.jsonl` with those metrics, the plan file and
the decision whether to run the plan as one piece or as a list of sub-intents.

### Phase 3: Execute

`holon execute` runs the executor agent in the sandbox on an execution branch cut from the plan branch. The executor
changes code, runs the tests and appends a summary row to `executions.jsonl`. When the plan lists sub-intents, each one
runs as a child flow, one after another, and merges into the plan branch before the next one starts.

### Phase 4: PR review loop

`holon review-loop` raises the pull request and reviews it with a three-agent reviewer ensemble (the default ensemble
size is `3`). The reviewers work independently on the same head and decide by consensus.

When the ensemble does not approve, a resolver agent fixes or rejects each finding and the ensemble reviews again. These
automated resolver iterations repeat up to the iteration limit, which is `25` by default.

The loop stops at unanimous approval: every reviewer approves with zero open findings. Approval leaves the pull request
ready for a human and merges nothing. See [review_consensus.md](review_consensus.md).

### Phase 5: Calibration

`holon calibrate` compares the predicted metrics with the actual ones. It writes the calibration report beside the plan
file, reconciles the execution record in `executions.jsonl` and commits on the `/calibrated` branch. The report then
joins the pull request.

### Phase 6: Human-only merge boundary

Only a human merges a root intent into `main`. Sub-intents merge only into the plan or execution branch that created
them. No agent and no command crosses this boundary. See [safety.md](safety.md).

## 3. Branch hierarchy and naming

| Level       | Pattern                                                                                          | Created by                             |
| ----------- | ------------------------------------------------------------------------------------------------ | -------------------------------------- |
| Root intent | `I-{timestamp}-{slug}/_`                                                                         | Phase 1, the intent creator            |
| Plan        | `I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}/_`                                     | Phase 2, the planner                   |
| Execution   | `I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}/E-{timestamp}-{ticker}-{model code}/_` | Phase 3, the executor                  |
| Calibration | `I-.../P-.../E-{timestamp}-{ticker}-{model code}/calibrated`                                     | Phase 5, calibration                   |
| Sub-intent  | `I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}--{index}-{child slug}/_`               | Phase 3, for a plan that lists a split |

**Timestamp ids.** A timestamp is the time of creation in epoch seconds, so ids sort by creation time. Two plans or two
executions created under one parent in the same second are kept apart by a `-2` to `-9` variant at the end of the id.

**The `/_` leaf suffix.** Git cannot hold a branch `a` and a branch `a/b` together. Each level therefore keeps its own
tip at `.../_`, and its children nest beside that tip. The calibration branch replaces `/_` with `/calibrated`.

**Ticker and model code.** The ticker is three capital letters that name the agent. The model code is a short form of
the model name. For example, the agent `claude-agent` has the ticker `CLA`, and the model `claude-fable-5-2` has the
model code `CF5.2`.

**Nesting.** A sub-intent branch is the parent branch without `/_`, then `--{index}-{child slug}`, then `/_`. In
practice the parent is the plan branch that listed the split. The sub-intent carries its own plan and execution levels
below its node.

**Length limits.** A slug is at most `32` characters and a full ref at most `255`. When a name would be longer,
`ref_names.py` shortens the slug and keeps the timestamps, tickers and model codes.

**Older descriptions.** Older descriptions write the plan segment as `P-{timestamp}-{agent}-{model}` and the execution
segment as `E-{timestamp}-{action}`. The builders produce `{ticker}-{model code}` for both. Section 2.2 of
[git_flow.md](git_flow.md) still writes a sub-intent as a nested `I-{timestamp}-{slug}` node, where the builder produces
`--{index}-{child slug}`. This document follows the builders.

**Worked example.** The four branches of one flow, from root intent to calibration:

```text
I-1797559632-hac-flow-guide-concepts/_
I-1797559632-hac-flow-guide-concepts/P-1797559739-CLA-CF5.2/_
I-1797559632-hac-flow-guide-concepts/P-1797559739-CLA-CF5.2/E-1797560453-CLA-CF5.2/_
I-1797559632-hac-flow-guide-concepts/P-1797559739-CLA-CF5.2/E-1797560453-CLA-CF5.2/calibrated
```

The full rules, including sub-intents decided at other levels, are in [git_flow.md](git_flow.md).

## 4. System of record

### Ledgers

Three append-only ledgers live under `holon-knowledge/ledger/`. Rows are added, never edited and never removed.

- `intents.jsonl` records each intent: its goal, constraints, entropy budget and parent links. Phase 1 writes it.
- `plans.jsonl` records each plan: its predicted metrics, its plan file and its decision on splitting. Phase 2 writes
  it.
- `executions.jsonl` records each execution summary (phase 3), the review rows and review summary (phase 4) and the
  calibration and reconciliation rows (phase 5).

A ledger may also have pending fragment files under `holon-knowledge/ledger/pending/`, which readers merge with the
canonical file. See [ledger_schema.md](ledger_schema.md) and [ledger_fragments.md](ledger_fragments.md).

### Rules and priors

The rules every flow follows live under `holon-config/`:

- `world/` holds the constraints and the ruleset every agent must follow.
- `metrics/` holds the EV and entropy coefficients.
- `hygiene/` holds the code hygiene baselines.
- `prompts/` holds the role prompt templates.

The engine itself is stateless. Configuration lives in `holon-config/`, experience in `holon-knowledge/` and work in Git
branches.

## 5. Execution playbook

The commands below are written as `holon <subcommand>`. From a checkout, the same commands run through the `./holon`
wrapper at the repository root.

### Unified run

`holon flow <intent.json> [flags]` runs phases 1 to 5 in order and stops with a pull request ready for a human.

```bash
# Run the whole flow
holon flow intents/my-task.json
# Check the stages and the branch names without running any agent
holon flow intents/my-task.json --dry-run --json
# Stop after the review loop
holon flow intents/my-task.json --skip-calibrate
# Resume a stopped run from its checkpoint
holon flow --checkpoint .holon/flow/checkpoint-my-task.json --from-stage review
```

| Flag                      | Default                                             | Meaning                                                                                                          |
| ------------------------- | --------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `--from-stage`            | none                                                | Resume from `intent`, `plan`, `execute`, `review` or `calibrate`.                                                |
| `--checkpoint`            | none                                                | Checkpoint file to resume from. A `--from-stage` resume without it uses the intent's checkpoint when one exists. |
| `--agent`                 | `HOLON_AGENT`, then the detected or fallback runner | Agent runner for every stage.                                                                                    |
| `--model`                 | `HOLON_MODEL`, then the runner's default model      | Model passed to the agent.                                                                                       |
| `--dry-run`               | off                                                 | Validate stages and branches; run no agent and make no commit.                                                   |
| `--json`                  | off                                                 | Print the status and the stage results as JSON.                                                                  |
| `--target-worktree`       | `.`                                                 | Worktree that selects the repository and the base branch.                                                        |
| `--skip-push`             | off                                                 | Push nothing; valid only with `--dry-run`.                                                                       |
| `--skip-calibrate`        | off                                                 | Skip phase 5.                                                                                                    |
| `--max-review-iterations` | `25`                                                | Limit of review iterations in phase 4.                                                                           |
| `--ensemble-size`         | `3`                                                 | Number of independent reviewers in each review iteration of phase 4.                                             |

`holon flow --help` prints the full list.

### Step by step

Each phase also has its own command. Running them by hand, in order, is equivalent to the unified run. Steps 1 to 3 may
start from the main checkout, which redirects them to the run's `flow-<slug>` worktree. Steps 4 and 5 refuse a worktree
that has the default branch checked out and exit with an error: run them in the `flow-<slug>` worktree, or name it with
`--target-worktree`.

1. Create the root intent branch from an intent file.

   ```bash
   holon intent intents/my-task.json
   ```

2. Generate a plan for the intent branch. `--agent` and `--model` choose the planner.

   ```bash
   holon plan I-1797559632-hac-flow-guide-concepts/_
   ```

3. Execute the plan branch in the sandbox. `--agent` and `--model` choose the executor.

   ```bash
   holon execute I-1797559632-hac-flow-guide-concepts/P-1797559739-CLA-CF5.2/_
   ```

4. Review the execution branch, in the `flow-<slug>` worktree or with `--target-worktree`. `--max-iterations` and
   `--ensemble-size` set the limits of the loop. The target may also be a pull request number.

   ```bash
   holon review-loop I-1797559632-hac-flow-guide-concepts/P-1797559739-CLA-CF5.2/E-1797560453-CLA-CF5.2/_
   ```

5. Calibrate the execution branch, in the `flow-<slug>` worktree or with `--target-worktree`. `--report-only` writes
   only the report, and `--no-commit` creates no branch and no commit.

   ```bash
   holon calibrate I-1797559632-hac-flow-guide-concepts/P-1797559739-CLA-CF5.2/E-1797560453-CLA-CF5.2/_
   ```

6. A human reviews the pull request and merges it. This phase has no command.

## 6. Boundaries

A flow runs across three layers. Each layer may do less than the one before it.

- **The main checkout.** The operator starts `holon flow`, `holon intent`, `holon plan` and `holon execute` here. It
  acts as the control plane: it selects the repository and the base branch. The flow never moves its `HEAD` and never
  works in a worktree that has the default branch checked out.
- **The flow worktree.** When the target worktree of one of those four commands has the default branch checked out, the
  run happens in a Git worktree named `flow-<slug>`, on the branch `flow-<slug>`, beside the main checkout. A target
  worktree on any other branch is used as it is. `holon review-loop` and `holon calibrate` are not redirected: they
  refuse a default-branch worktree and are run in the flow worktree. Every stage of the run shares this one worktree.
  The host does the fetches, the pushes and the pull request calls from here.
- **The containerised sandbox.** Each agent dispatch runs in a fresh container that bind-mounts the flow worktree. The
  agent works in place and only commits. The repository config, the hooks and the admin files of other worktrees are
  read-only inside the container, and the container does not push.

This is one worktree per flow run, not one per agent. Isolation between agents comes from the container, and isolation
between flows comes from the worktree and the branch namespace.

Git branches and the sandbox are the safety boundary, and the human merge is the last gate. See [safety.md](safety.md)
and [git_flow.md](git_flow.md).
