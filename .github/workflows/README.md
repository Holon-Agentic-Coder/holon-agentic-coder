# GitHub Actions Workflows

This directory contains the CI/CD workflows for the `holon-agentic-coder` project.

## Workflows

- `make.yml`: Runs on pushes to `main`, on pull requests into any base branch, in the merge queue, on a manual run and
  once a day (03:41 UTC) across both `ubuntu-latest` and `macos-latest`. It verifies `uname -m`, `make help`, and
  default `make`. The `macOS gate` job decides the macOS leg on `ubuntu-latest`; it runs in full only in the merge
  queue, on the daily schedule and on a manual run (see "macOS Relevance Gate" and "The macOS gate job" below).
- `test-hygiene.yml`: Runs on pushes to `main` and on pull requests into any base branch on `ubuntu-latest`. It executes
  fast repository hygiene in an isolated job:
  - Verifying lockfile currency with `uv lock --check` and `git diff --exit-code uv.lock`.
  - Running static linting with `uv run ruff check .`.
  - Checking formatting with `uv run ruff format --check .`.
  - Installing Prettier (`prettier@3.10.2`) unconditionally in `Install Prettier` directly after `Set up Node.js` and
    checking markdown formatting through `scripts/pinned_prettier.py` (run by
    `python3 scripts/pinned_prettier.py --check "**/*.md"` on a bookkeeping-only push and by `uv run task lint-docs` in
    the full run), which executes only an installed Prettier matching that pin and never calls `npx`.
  - Running the whole lint chain natively in `Run native lint` through
    `uv run task check && uv run task lint-json && uv run task lint-yaml && uv run task lint-shell`, so the workflow
    invokes no `make` target.
  - Validating repository cleanup via `uv run task clean`.
- `test-unit.yml`: Runs on pushes to `main` and on pull requests into any base branch across both `ubuntu-latest` and
  `macos-latest`. It executes unit tests
  (`uv run pytest -m "not integration_test and not stress" --junitxml=unit-report.xml`) using cached `uv` dependencies.
  On ubuntu the suite is split over three parallel `unit-shard` jobs, and the required check `unit (ubuntu-latest)` is
  the roll-up job behind them; see "Ubuntu Shards" below. The macOS leg runs as two parallel shards, each running the
  test files that `scripts/unit_test_shard.py` assigns to it by a stable sha256 hash of the file path, so every file
  runs exactly once. On pull requests and pushes to `main` the macOS shards skip their expensive steps and run in full
  in the merge queue, on the daily schedule and on a manual run; see "macOS Relevance Gate" below. The `macOS gate` job
  decides both shards on `ubuntu-latest`; see "The macOS gate job" below.
- `test-stress.yml`: Runs on pushes to `main` and on pull requests into any base branch on `ubuntu-latest`. It runs the
  two stress tests, which re-run the unit suite in a child process, and measures their execution time in its own
  workflow:
  - Three parallel `Workspace survival shard` jobs run the workspace-survival test, each on its part of the unit suite.
    Every shard makes all survival checks and runs all negative controls. The required check
    `Workspace survival (ubuntu-latest)` is the roll-up job behind them; see "Ubuntu Shards" below.
  - Three parallel `Hermetic canary guard` jobs run the test files that can reach the workspace against the canary
    workspace, each on its part of them; see "The canary shards" below.
- `test-integration.yml`: Runs on pushes to `main` and on pull requests into any base branch on `ubuntu-latest`. It
  builds all sandbox Docker images via `./apps/sandbox-executor/build_all_images.sh --output-log` and executes
  integration tests that require Docker services. For why containerized tests run exclusively on Linux, see
  [macos-docker.md](../macos-docker.md).
- `docker-build.yml`: Runs on pushes to `main` and on pull requests into any base branch. It builds Docker images with
  multi-architecture Buildx caching, incorporating timing gate checks.
- `test-ledger-invariants.yml`: Runs on pull requests into any base branch (`opened`, `synchronize` and `reopened`) on
  `ubuntu-latest`, with `contents: read` only. It runs `scripts/check_ledger_stores.py` (exactly three ledgers) and
  `scripts/check_ledger_rows_append_only.py` (no ledger row of the merge base changed, moved or disappeared on the
  head). It uses neither the bookkeeping gate nor the timing gate, because ledger-only pull requests are the ones it
  must check, so it is not one of the six gated pull-request workflows below.
- `build-images.yml`: Manual dispatch workflow to build and verify Docker container images with multi-architecture
  Buildx caching.
- `ci-durations.yml`: Runs daily at 04:23 UTC and on manual dispatch, with read-only permissions (`actions: read`,
  `contents: read`). It builds the CI duration report described below and uploads it as the `ci-durations` artefact.
- `promote-ledger.yml`: Promotes pending ledger fragments through a bot-opened pull request into `main`. It runs daily
  at 03:41 UTC and on manual dispatch (with a boolean `force` input), under the `promote-ledger` concurrency group. It
  runs `holon ledger promote` (see [Promotion](../../docs/ledger_fragments.md#promotion)), commits the ledger-only
  result on a `holon-ledger-promote/run-<run id>` branch and opens a pull request into `main` with the
  maintainer-provided `HOLON_LEDGER_BOT_TOKEN` secret; it never pushes to `main` and never merges. Without the secret it
  emits a `::warning::` naming the pending fragment count and stating that post-merge promotion pull requests promote
  pending fragments, the scheduled run being an optional fallback when the secret is set. See "Ledger Promotion" below.
  It has no `pull_request` trigger, so it is not one of the six pull-request workflows and has no bookkeeping gate.

### Pull requests into any branch

None of the six gated pull-request workflows, nor `test-ledger-invariants.yml`, filters the `pull_request` trigger by
base branch. A decomposed plan runs child intents whose pull requests are stacked on the plan branch that listed them,
not `main`; with a `main`-only filter they received no checks, and the Stage 4 review loop halted with
`test results not measured` even when every reviewer approved. The `push` trigger stays on `main`, so a commit on an
intent branch is checked once, by its pull request, and a push to `main` once, by `push`. The timing gate on a stacked
pull request still compares against the `main` baselines. `apps/sandbox-executor/tests/test_workflow_triggers.py` fails
if a base-branch filter returns to any `pull_request` trigger or if `push` widens beyond `main`.

Every job ends with the CI timing regression gate described below, except the macOS gate jobs, the roll-up jobs and the
jobs of `main-capacity-rerun.yml`, `test-commit-trailers.yml`, `test-ledger-invariants.yml`,
`test-no-harness-references.yml` and `test-self-doc-behavior.yml`. The six pull-request workflows also trigger on the
`labeled` and `unlabeled` activity types, so every label event starts them. The bookkeeping-only push gate described
below then decides what the jobs do: adding or removing a label that a workflow reads (the override label
`timing-regression-accepted`, `module-budget-change` or `ci-macos`) runs every job in full, and any other label skips
the expensive steps when the same job already passed on the same commit. All six grant their job `actions: read`: the
timing gate reads the baseline artefacts with it, and the bookkeeping gate reads the earlier runs and their jobs.

## Ubuntu Shards

The ubuntu unit suite (`test-unit.yml`) and the workspace-survival suite (`test-stress.yml`) each run in three parallel
jobs with `fail-fast: false`. `UBUNTU_SHARDS` in `scripts/ci_timing_shards.py` is the one place for the count: the
roll-up reads it, and the tests fail when a number in a workflow differs from it.

| suite              | shard jobs                                               | required roll-up check               |
| ------------------ | -------------------------------------------------------- | ------------------------------------ |
| unit               | `unit-shard (ubuntu-latest, shard N of 3)`               | `unit (ubuntu-latest)`               |
| workspace survival | `Workspace survival shard (ubuntu-latest, shard N of 3)` | `Workspace survival (ubuntu-latest)` |

### How the files are split

Every shard collects the whole unit selection and gives the output to `scripts/unit_test_shard.py` with
`--timings scripts/unit_test_timings.json`. The script takes the files from the slowest to the fastest and puts each one
into the shard with the smallest total so far. A file without a recorded time goes to the shard that the sha256 hash of
its path names, so a new test file always runs, exactly once, and moves no other file. The macOS shards pass no timings
and are split by that hash alone.

`scripts/unit_test_timings.json` holds the seconds per test file. Take the numbers only from recorded CI durations, that
is from the `ci-timing-test-unit-unit-ubuntu-latest` record of a successful `main` run, never from a local run. The
committed numbers date from before the split; since then the unit records of the three shards of one run take its place
together. Old numbers cost only balance, never coverage.

A unit shard runs its files directly. A survival shard runs the workspace-survival test, which clones the repository
into a simulated executor workspace and runs the files of the shard from inside it, plus every negative control. The
step "Assert the stress suite really ran" fails when the survival test or one of the controls is missing, skipped or
failed.

### The roll-up

Each shard uploads a summary (`unit-shard-summary-N` or `survival-shard-summary-N`, kept for 1 day) with its file list,
the number of collected tests and the number of tests that ran. The roll-up job runs under `always()`, because GitHub
counts a skipped required check as passed. It passes only when the result of the whole matrix is `success` and
`scripts/ci_shard_rollup.py` finds one valid summary per shard, with no file in two shards, no empty file list, no
collection error, no failed test, and as many tests run as were collected. It also passes when the bookkeeping gate
skipped every shard. A failed, cancelled, timed-out or skipped shard fails the roll-up.

- "Re-run failed jobs" is right when one shard failed: the new summary of that shard replaces the old one.
- "Re-run all jobs" is needed when the roll-up reports `Mixed skipped and executed shards`: some shards were skipped by
  the bookkeeping gate and others ran. A second attempt always runs every shard in full.

### The canary shards

The canary guard uses the same shard count. `Hermetic canary guard (ubuntu-latest, shard N of 3)` gets its shard in
`CANARY_SHARD`, as `N of 3`. The test computes the canary selection, keeps the files of its shard and checks the canary
workspace after them. Without `CANARY_SHARD`, as in a local run, it runs the whole selection. A value that names no
shard and a shard without a file fail the test.

Only the guard test itself reads `CANARY_SHARD`. It removes the variable from the environment of the child suite, so
none of the processes below the guard sees it: the `uv run pytest` child, its xdist workers, and the `git`, `uv` and
Python processes that the tests of the child suite start. `test_a_test_of_the_child_suite_sees_no_canary_shard` runs
such a child and checks this.

The canary shards have no roll-up job, because no required check depends on them: each shard is a check of its own. Each
one also decides alone in the bookkeeping gate whether it may skip. The files are therefore split by the hash of the
path alone, like the macOS shards: a split by timings could move a file from a failed shard into one that skips.

### Timing gates and roll-ups

A roll-up job asks no bookkeeping gate, has no `Full run completed` step and has no timing gate. The flow counts a red
shard and its red roll-up as one failing check, so one cause is handed over once.

The timing gates are in the shard jobs, one each. For the automatic timing rerun of Stage 5 (see `docs/git_flow.md`), a
red roll-up counts as a timing-gate failure only when every shard of its matrix is reported, and each shard ended
successfully or failed only in its timing gate. A shard that is missing, still running, cancelled or failed in any other
step means no rerun.

## Bookkeeping-Only Push Gate

The flow pushes plan files, execution reports and ledger rows to a pull request several times. Such a push cannot change
a test result, yet every push used to run every job in full. `scripts/ci_bookkeeping_gate.py`, called through the
composite action `.github/actions/bookkeeping-gate`, lets a job skip its expensive steps after such a push. Every job
still starts, reports under its usual name and ends green, so required status checks are satisfied. The script uses the
standard library only and runs on the runner's own `python3`, with four sibling modules: `ci_bookkeeping_api.py` (the
REST reads), `ci_bookkeeping_context.py` (the event of the run, re-exported by `ci_bookkeeping_api.py`),
`ci_bookkeeping_chain.py` (the walk through earlier runs) and `ci_main_push_gate.py` (the decision for a push to `main`,
see "Pushes to main"). It also imports `scripts/ci_timing_gate.py`, the source of the request builder, the opener, the
override label name and the step-summary writer.

### Bookkeeping paths

A path is bookkeeping when it lies under one of three roots, `plans/`, `executions/` or `holon-knowledge/`, and names a
markdown, JSON or JSONL file: its name ends in `.md`, `.json` or `.jsonl`, in lower case. Paths are matched on whole
components: the first component must be exactly one of the roots and a file name must follow it. So `plans_helper.py`,
`docs/plans/x.md` and a file named `plans` are not bookkeeping.

The three file types are the ones that the hygiene job still checks on a skipped push (see "What still runs on a skip").
A file of any other type under a root, such as `plans/tool.py` or `executions/run.sh`, is not bookkeeping, because a
skipped job would not check it at all.

A rename counts with both of its names, so a file that moves into or out of a root, or to another file type, is not
bookkeeping.

### When a job skips

"Bookkeeping gate" is the first step after the checkout in every job of the six pull-request workflows. It says "skip"
only on positive evidence, and every doubt or error runs the full job. All of the following must hold:

- The run is the first attempt of a `pull_request` run, and its action is `synchronize` (a push), `labeled` or
  `unlabeled`.
- For a push: the new head is strictly ahead of the previous head, the comparison lists fewer than 300 files, and every
  changed path is bookkeeping.
- For a label event: the label is not one that a workflow reads.
- The same job really succeeded in the newest earlier run of the same workflow on the same branch, and that run was on
  the previous head (for a label event: on the current head). When that run was itself skipped, the gate walks back
  through the skipped runs to the last real success, at most 20 runs, and then requires that every path changed between
  that commit and the new head is bookkeeping.
- No run on the way names more than one pull request.

### Pushes to main

A merge to `main` used to run every job again, although the merged pull request's head had already passed the same jobs
on the same tree. In `test-unit.yml` and `test-stress.yml` (the `GATED_WORKFLOWS` of `scripts/ci_main_push_gate.py`) a
push to `main` is therefore decided by that module instead of the rules above. It says "skip" through one of two rules.

Right after the event check (first attempt, complete event), `scripts/ci_main_push_superseded.py` reads the tip of
`main`. When the pushed commit is a strict ancestor of that tip (the compare from the pushed commit to the tip answers
`ahead`), it says "skip" (`main-push-superseded`): the tip's own push run tests a superset tree. The check does not
confirm that such a run exists (a `[skip ci]` tip has none); the daily `schedule` run is the backstop. The pushed commit
being the tip, any other compare status and every error give no opinion, and the rules below decide.

Otherwise it says "skip" (`main-push-tested-tree`) only when all of the following hold, in this order:

- The run is the first attempt and names the pushed commit, the workflow file, the job and its run number.
- Exactly one pull request is associated with the pushed commit; it was merged, its base is `main` and its merge commit
  is the pushed commit. For a rebase merge the merge commit is the rebased tip, so it skips only when the next rule
  holds too.
- The tree of the pushed commit equals the tree of the pull request's head commit. The head already contained `main`, so
  the merge ref that the head's run tested had the same tree too. When `main` moved after the head's run, the trees
  differ and the jobs run in full.
- The newest pull-request run of the same workflow on the head commit (of the newest five) that holds exactly one job
  with this job's name and runner label, and whose pull request list is empty or names the merged pull request with base
  `main`, shows that job `completed` with conclusion `success`, and its `Full run completed` step succeeded (a real
  success) or was skipped (the job's own gates, the bookkeeping gate or the macOS relevance gate, proved it on an
  ancestor). The detail of the decision line says which of the two it was. While that job is still queued or in
  progress, the gate polls it every 30 s for up to 900 s (the head job's own runtime) and decides on its settled result;
  the detail then names the seconds waited. A missing head run never waits. The bound applies to each decision: the
  macOS gate job of `test-unit.yml` makes three decisions in sequence, one for the ubuntu shards and one for each macOS
  shard, so together they can wait up to 2700 s. The ubuntu unit shards start only after the whole gate job.
- For an ubuntu shard this evidence is the whole matrix of the head's run: all three shards are real successes and their
  roll-up job is green, or all three were skipped and the next rule decides. A missing or red shard, a mixed matrix or a
  red roll-up runs the shard in full.
- When that step was skipped and the head commit is a merge commit, the walk through the skipped runs on the head branch
  reaches a real success, and every path changed between that commit and the head is bookkeeping. A merge-push skip
  (`merge-push-clean-main-merge`) is never enough: it proves both parents, but no job ran the merged tree.

Every missing piece of evidence runs the full job under a rule of its own, and every API error or unexpected answer is
`api-error`, so the job runs in full. A re-run of a main push always runs in full. Reading the pull requests of a commit
needs `pull-requests: read`, which every job that asks the gate in these two workflows holds beside `contents: read` and
`actions: read`; no job holds a write permission. Both workflows also run once a day on a `schedule` trigger: the gate
never skips a scheduled run (`event-not-pull-request`), so `main` is tested in full at least once a day whatever the
pushes decided. A push to `main` in any other workflow keeps `event-not-pull-request` and runs in full.

These rules belong to `scripts/ci_main_push_gate.py` (`main-push-superseded` to `scripts/ci_main_push_superseded.py`):

| rule                                | meaning                                                                                      |
| ----------------------------------- | -------------------------------------------------------------------------------------------- |
| `main-push-tested-tree`             | skip: the pushed tree was tested by this job on the merged pull request's head               |
| `main-push-superseded`              | skip: the pushed commit is a strict ancestor of the tip of `main`, whose push run tests it   |
| `main-push-rerun-attempt`           | the run is a second or later attempt                                                         |
| `main-push-incomplete-event`        | the environment lacks the pushed commit, the workflow file, the job name or the run number   |
| `main-push-no-pull-request`         | no pull request is associated with the pushed commit (a direct push)                         |
| `main-push-several-pull-requests`   | more than one pull request is associated with the pushed commit                              |
| `main-push-pull-request-not-merged` | the pull request is not merged, its base is not `main` or its merge commit is another commit |
| `main-push-tree-mismatch`           | the pushed tree differs from the tree of the pull request's head                             |
| `main-push-head-job-missing`        | no run on the head commit holds exactly one job with this job's name and runner label        |
| `main-push-head-job-not-finished`   | the job on the head commit was still queued or in progress after the 900 s wait (every 30 s) |
| `main-push-head-job-not-successful` | the job on the head commit failed or was cancelled; the detail names the conclusion          |
| `main-push-head-job-unverified`     | the job on the head commit succeeded but has no `Full run completed` step                    |
| `main-push-head-skip-unproven`      | the job on a merge head was skipped; no real success has only bookkeeping changes since      |

### Merge pushes

A push that merges the base branch into the pull request's head ("Merge remote-tracking branch origin/main") changes,
against the previous head, every file that `main` changed since the branch point, so the rules above run it in full
under `non-bookkeeping-change` or `diff-too-large`. Such a `synchronize` push is then handed to
`scripts/ci_merge_push_gate.py`. When the new head is not a merge commit, the gate keeps its own decision, except in the
hygiene job. Otherwise the module decides, and it says "skip" (`merge-push-clean-main-merge`) only when all of the
following hold, in this order:

- The job is not `hygiene` and the workflow is not `test-hygiene.yml`.
- The new head has two parents, the first is the previous head, and the event names the base branch.
- The job really succeeded on the previous head (the walk and the diff rule of "When a job skips").
- The newest push run of the workflow on the base branch on the merged-in commit (the second parent) that holds this job
  shows a real success.
- A merge base exists, and the trees of the merge base, both parents and the head are complete.
- Every path of the head holds the file-level three-way merge: no conflict was resolved by hand.
- The two sides changed no common path and no path in a common parent directory. Bookkeeping paths are left out of this
  rule and the next two.
- Neither side changed `pyproject.toml`, `uv.lock`, `Makefile` or `.python-version` at the root, an app's
  `pyproject.toml` or a workflow file while the other side changed any path.
- When both sides changed files under `apps/` or `scripts/`, every such file is a regular Python file other than
  `conftest.py` that parses, and no file of one side imports a module of the other or is its `test_<stem>.py`.

These rules belong to `scripts/ci_merge_push_gate.py`:

| rule                                        | meaning                                                                                    |
| ------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `merge-push-clean-main-merge`               | skip: both parents really passed this job and the merge combined changes that do not touch |
| `merge-push-hygiene-never-skipped`          | the job is the hygiene job, which never skips on this route                                |
| `merge-push-not-two-parents`                | the new head is not a commit with two parents                                              |
| `merge-push-first-parent-not-previous-head` | the first parent of the new head is not the previous head                                  |
| `merge-push-incomplete-event`               | the event lacks the base branch of the pull request                                        |
| `merge-push-base-run-missing`               | no push run of the workflow on the merged-in commit holds this job                         |
| `merge-push-base-run-not-finished`          | the job on the merged-in commit is still queued or in progress                             |
| `merge-push-base-run-not-successful`        | the job on the merged-in commit failed or was cancelled; the detail names the conclusion   |
| `merge-push-base-run-unverified`            | the job on the merged-in commit succeeded but its `Full run completed` step did not        |
| `merge-push-no-merge-base`                  | the two parents have no merge base                                                         |
| `merge-push-tree-truncated`                 | the API cut a tree of the merge base, a parent or the head short                           |
| `merge-push-conflict-resolution`            | a path of the head differs from the three-way merge of its parents                         |
| `merge-push-overlapping-change`             | both sides changed the same path or paths in the same directory                            |
| `merge-push-config-change`                  | one side changed a dependency, tool or workflow file and the other side changed any path   |
| `merge-push-unanalysable-change`            | a file both sides could couple through is not a regular Python file that parses            |
| `merge-push-scan-too-large`                 | the import scan needs more blob reads than the module allows                               |
| `merge-push-related-change`                 | a file of one side imports a module of the other side or is its test                       |
| `merge-push-api-error`                      | an API call failed or answered in an unexpected shape; the detail names the class          |

No job ran the merged tree, so a merge-push skip is never evidence for a later push to `main`
(`main-push-head-skip-unproven`).

### The marker step

A job that the gate skipped also concludes `success`, so the conclusion of an earlier job proves nothing. Every job
therefore ends with the step `Full run completed`, which runs only when the gate said "run" and every earlier step
passed. An earlier job counts as a real success only when this step succeeded. Runs from before the gate existed have no
marker step, so the first bookkeeping-only push after the gate reaches a pull request runs in full once
(`previous-run-unverified`).

### The macOS gate job

A `macos-latest` leg that only skips its steps would still wait in the macOS runner queue, which is short of runners and
often the slowest part of a bookkeeping-only push. `test-unit.yml` and `make.yml` therefore decide their macOS legs in a
separate job, `macOS gate` (job key `gate`), on `ubuntu-latest`. It asks the bookkeeping gate once per macOS leg (`unit`
with `shard 1 of 2` and with `shard 2 of 2`; `build` with `macos-latest`), runs the macOS relevance gate unless every
bookkeeping decision already skips, and ends with the step `macOS legs skipped`. That step runs only when every macOS
leg may skip, and the job output `skip` is `true` exactly when it succeeded.

The matrix job keeps its matrix, its check names and its own "Bookkeeping gate" step. It has `needs: gate` and the
job-level condition `!cancelled()` (written `${{ !cancelled() }}`), so a failed gate job leaves the output empty and
every leg runs in full. Its `runs-on` sends a macOS leg to `ubuntu-latest` when the gate job said "skip". The step
`macOS gate decision` (`id: macos_gate`) turns the same condition into a step output, and every expensive step and
`Full run completed` carry `steps.bookkeeping.outputs.skip != 'true' && steps.macos_gate.outputs.skip != 'true'`. A
redirected leg therefore runs no test, never claims a full run, and still reports `success` under its usual required
check name, such as `unit (macos-latest, shard 1 of 2)`; the chain counts it as skipped by the gate, as before.

The ubuntu unit shards share one answer of this job: the step `Bookkeeping gate (ubuntu shards)` asks once, the output
`ubuntu-skip` carries the answer, and it needs real evidence of all three shards and of their roll-up. Three questions
at different times could give three answers.

The ubuntu leg of `make.yml`, and the jobs of `test-integration.yml`, `test-stress.yml`, `test-hygiene.yml` and
`docker-build.yml`, keep the in-job gate and need no gate job: they request no macOS runner. Each
`Workspace survival shard` therefore asks for itself, with the same rule about the evidence of all shards. In the rare
case that one shard runs while another skips, the roll-up fails and asks for "Re-run all jobs". A job-level skip would
also drop the matrix part of a required check name, and the hygiene job must still run Prettier and jq on a skipped
push.

A macOS leg that GitHub reports as skipped at job level has no steps, so it cannot carry `Full run completed`.
`scripts/ci_bookkeeping_gate_job.py` counts such a job as skipped by the gate only when the same run holds a successful
`macOS legs skipped` step, even when that run was later cancelled; any other job-level skip, such as one in a run whose
gate job never reached that step, is not successful and the next push runs in full.

### Verifying after merge

On the first pull-request run after this change, check that `Test - Unit / unit (macos-latest, shard 1 of 2)`,
`Test - Unit / unit (macos-latest, shard 2 of 2)` and `Run Make / build (macos-latest)` still appear under these names.
On a bookkeeping-only push, the `macOS gate` job shows `macOS legs skipped` as run, and the macOS checks finish in
seconds on an `ubuntu-latest` runner.

### Reading the gate output

The gate prints one line in the "Bookkeeping gate" step log and adds the same line to the step summary, for example
`bookkeeping-gate: decision=RUN rule=non-bookkeeping-change detail=scripts/x.py`. The rule is the reason for the
decision.

Rules that skip:

- `bookkeeping-only`: a push that changed only bookkeeping paths since the last real success of this job.
- `label-not-result-affecting`: a label event with a label that no workflow reads, on a commit this job already passed.

Rules that run the full job:

- `event-not-pull-request`: the run is a scheduled or manual run, a push to `main` in a workflow other than the two of
  "Pushes to main", or any other event.
- `rerun-attempt`: the run is a second or later attempt.
- `action-not-eligible`: the pull request was opened or reopened, or the action is unknown.
- `result-affecting-label`: the label that was added or removed is one that a workflow reads.
- `missing-previous-head`: the event of a push names no previous head.
- `incomplete-event`: the event or the environment lacks the head commit, the branch, the workflow file, the job name,
  the run number, the run attempt or the label name.
- `force-push-or-diverged`: the new head is not strictly ahead of the commit it is compared with (a force push or a
  rebase).
- `diff-too-large`: the comparison lists 300 files or more, which is the most the API returns, so the list may be cut
  short.
- `non-bookkeeping-change`: a changed path lies outside the three roots or is not a markdown, JSON or JSONL file; the
  detail names the first such path.
- `previous-run-missing`: there is no earlier run of this workflow on the branch, the newest one is on another commit,
  it holds no single job with this job's name, or every earlier run was skipped. For a `synchronize` push whose newest
  earlier run is on an older commit (GitHub Actions created no run for the commits in between, as when a review and a
  calibration push land seconds apart), the gate walks the single-parent history from the previous head back to that
  commit, at most 20 commits, and continues as if the run were on the previous head only when every commit on the way is
  bookkeeping-only; a merge or root commit, a non-bookkeeping, diverged or too large compare, or a longer history keeps
  this rule, with the blocking rule in parentheses after "run N is on another commit". Label events still need the
  newest earlier run on the current head.
- `shared-head-branch`: an earlier run on the way names more than one pull request, so several open pull requests share
  the head branch and the run may belong to another one; the detail names the run and the count.
- `previous-run-not-finished`: an earlier run on the way is still queued or in progress.
- `previous-run-not-successful`: the job failed or was cancelled in an earlier run; the detail names the conclusion.
- `previous-run-unverified`: the job succeeded in an earlier run that has no marker step.
- `chain-too-long`: the newest 20 earlier runs were all skipped and older runs exist; the gate does not look further
  back.
- `api-error`: a GitHub API call failed or answered in an unexpected shape, or the gate itself failed; the detail names
  the error class and never its text.

### What still runs on a skip

The steps that only record a time ("Record job start time", "CI Timing Gate (Start)") still run. The hygiene job also
keeps "Set up Node.js" and the unconditional "Install Prettier" step (`prettier@3.10.2`) directly after it, then runs
`python3 scripts/check_json_files.py` (the standard `json` module over every JSON and JSONL file) and
`python3 scripts/pinned_prettier.py --check "**/*.md"` (Prettier over every markdown file), so the pushed plans, reports
and ledger rows are still checked. The timing checks are skipped: a job of a few seconds says nothing about a slow-down.

### Forcing a full run

- Re-run the job or the workflow: a second attempt always runs in full.
- Close and reopen the pull request.
- Start the workflow by hand (`workflow_dispatch`); this also runs a skipped main push's jobs in full on `main`.
- Re-run a main push: a second attempt always runs in full.
- Push any change that is not a bookkeeping path, for example a file outside the three roots.

These routes force the bookkeeping gate only. The macOS legs follow "macOS Relevance Gate" below: a re-run or a reopened
pull request still skips them, and a manual run forces them.

An empty commit does not force a full run: it changes no path, so it counts as bookkeeping-only.

### Limits

- A skipped run does not test a base branch that moved since the last real success. The next push with another change
  and a re-run run in full. The push to `main` after the merge runs in full unless its tree equals the tested head's
  tree, and the daily scheduled run of `test-unit.yml` and `test-stress.yml` always runs in full.
- Tests that read the real plans and ledgers do not run on a skipped push. They run on the next full run and on `main`.
- The gate finds the earlier runs by workflow and head branch, not by pull request, so it assumes one open pull request
  per head branch. It runs in full when an earlier run names several pull requests (`shared-head-branch`), but the API
  lists only the open ones: after a second pull request from the same branch is closed, the gate may count a run of that
  pull request as an earlier run of this one.
- The gate does not notice a retargeted base. After the base branch of a pull request is changed, a bookkeeping-only
  push can still skip on the strength of a real success against the old base. Close and reopen the pull request to test
  against the new one.
- Skipped jobs appear as very short points in the CI duration report.
- A main push that the gate skipped uploads no timing record ("Upload timing record" then ignores the missing file), so
  the timing baselines come from the main pushes that still run in full. A macOS unit leg that the `macOS gate` job
  skipped on a main push uploads nothing either: the unit upload also ignores the missing file when
  `steps.macos_gate.outputs.skip` is `'true'`, and the daily scheduled run uploads the unit records too. After a quiet
  month a job may have fewer than five records; the timing gate then only warns and the 900 s ceiling still applies.
- A head run whose pull request list is empty is accepted, because the API may drop a merged pull request from it. If
  another pull request with the same head commit against another base ran the jobs and its run names no pull request, a
  main push can skip on that run's merge ref; the tree check still requires the head to hold the pushed tree.
- A main push skips on the pull-request head's judgement, including a head job that a gate skipped. A defect that only a
  full run on `main` would catch can stay on `main` until the next daily scheduled run.
- A merge push skips when the two sides share no path, no directory and no direct import or test name. A coupling the
  module does not see, such as a transitive import, a data file or a fixture, can let a merge push skip a job that the
  merged tree would fail. The next full run, the daily scheduled run and the flow's CI check on the final head catch it.
- The marker step proves a real success only while no step of the job uses `continue-on-error`. The wiring test rejects
  that key in the six workflows.

### Checklist for later changes

- A new job in one of these workflows, or a new pull-request workflow, needs three things: the "Bookkeeping gate" step
  (`id: bookkeeping`) directly after the checkout, the guard `if: steps.bookkeeping.outputs.skip != 'true'` on every
  later step that is not cheap, and `Full run completed` as its last step with exactly that guard. The job also needs
  `actions: read`. `apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py` enforces this.
- A new `macos-latest` leg belongs in a workflow with a `macOS gate` job: one "Bookkeeping gate" step for the leg in
  that job, the redirecting `runs-on`, `needs: gate` and the `macos_gate` guard. The same test file fails on a workflow
  outside `test-unit.yml` and `make.yml` that names `macos-latest` outside a comment.
- A workflow whose jobs should skip on pushes to `main` must be added to `GATED_WORKFLOWS` in
  `scripts/ci_main_push_gate.py`, hold `pull-requests: read` and a daily `schedule` trigger, and make its timing upload
  ignore a missing record on a skip; the same test file checks the two workflows in that tuple.
- A new label that a workflow reads must be added to `RESULT_AFFECTING_LABELS` in `scripts/ci_bookkeeping_gate.py`. The
  same test file scans the workflows for label names and fails on one that is missing. A label that a gate script reads
  from the event belongs there too: `ci-macos`, read by the macOS relevance gate below.
- A new rule name must be described in the list above. The same test file compares the list with the constants of the
  scripts.

## macOS Relevance Gate

The `macos-latest` legs (`unit (macos-latest, shard 1 of 2)`, `unit (macos-latest, shard 2 of 2)` and
`build (macos-latest)`) wait longest for a runner, and the hosted macOS pool is shared by pull-request heads, pushes to
`main` and merge groups. The merge queue already runs every macOS leg on the exact tree that lands on `main`, so
`scripts/macos_relevance.py`, called through the composite action `.github/actions/macos-relevance-gate`, leaves the
macOS legs to the merge queue: they run in full only in the merge queue (`merge_group`), on the daily schedule
(`test-unit.yml` at 03:23 UTC, `make.yml` at 03:41 UTC) and on a manual run (`workflow_dispatch`), and skip their
expensive steps on pull requests and pushes to `main`. The gate runs once for all macOS legs of a workflow, in the
`macOS gate` job on `ubuntu-latest` (see "The macOS gate job" above), so the legs skip or run together. Each skipped leg
still starts, on `ubuntu-latest`, keeps its check name and ends green, so the required status checks are satisfied. The
ubuntu legs, the bookkeeping gate and the Workspace survival jobs are unchanged. The decision rules and log lines live
in `scripts/macos_relevance_judgement.py`; the per-file rules used by the replay live in
`scripts/macos_relevance_rules.py` (its content patterns in `scripts/macos_relevance_patterns.py`) and the git reads in
`scripts/macos_relevance_git.py`. All of them use the standard library only and run on the runner's own `python3`.

### When the legs run

"macOS relevance gate" is the step of the `macOS gate` job directly after its "Bookkeeping gate" steps. It runs only
when the bookkeeping gate said "run" for at least one macOS leg. It decides from the event name and the pull request's
labels alone and never calls git. The rules, run rules first and skip rules last:

- `full-run-event`: any event other than a pull request or a push, such as `merge_group`, `schedule`,
  `workflow_dispatch` or an empty event name; the legs run in full on `macos-latest`.
- `force-label`: the pull request carries the `ci-macos` label, compared without case.
- `changed-files-unreadable`: replay only; git failed or the replayed commit has no parent.
- `no-changed-files`: replay only; the commit changes nothing against its first parent.
- `sensitive-path`: replay only; a changed file is platform-sensitive by its path; the detail names the first one, its
  side and the reason.
- `sensitive-content`: replay only; a changed Python file is platform-sensitive by its content, new or old.
- `internal-error`: the catch-all: the gate itself failed and the legs run; the detail names the error class. The action
  also falls back to "run" when the script cannot start.
- `merge-queue-only`: a pull request without the `ci-macos` label, or a push to `main`, whatever the run attempt; the
  legs skip and are left to the merge queue.
- `all-neutral`: replay only; every changed file is neutral; the detail gives the count.

The per-file rules below judge a commit against its first parent (`git diff --name-status -z -M`) and read the old and
new contents from local git, with no file cap and no API call. They no longer decide a CI run; they remain for the
replay.

### Sensitive paths

A changed file is sensitive by path, whatever its content, when its new path or, for a rename or a deletion, its old
path is one of:

- any `pyproject.toml` or `uv.lock`, at any depth;
- every path under `.github/` (workflows, actions, this README);
- the gate itself and the CI gates it runs with: `scripts/macos_relevance*.py`, `scripts/ci_bookkeeping_gate.py`,
  `scripts/ci_bookkeeping_api.py`, `scripts/ci_bookkeeping_context.py`, `scripts/ci_bookkeeping_chain.py`,
  `scripts/ci_timing_gate.py` and `apps/sandbox-executor/tests/test_macos_relevance*.py`;
- shell: `*.sh`, `*.bash`, `*.zsh`, `Makefile`, the repository launcher `holon`, and any Python or extension-less file
  whose first line is a `#!` shebang naming `sh`, `bash` or `zsh`;
- containers: `Dockerfile`, `Dockerfile.*`, `*.Dockerfile`, `docker-bake.hcl`;
- launcher and keychain code: everything under `apps/sandbox-executor/src/sandbox_executor/launcher/`,
  `apps/sandbox-executor/src/sandbox_executor/entrypoint/` and `apps/sandbox-executor/entrypoint/`, and any file whose
  name contains `keychain`, `launcher` or `credential` (any case);
- test-wide configuration: every `conftest.py`.

### Sensitive content

Every changed Python file (`.py`), tests included, is read in its new and its old version. Each line, without its `#`
comment, is matched against these regular expressions; the first match decides and is printed with its reason:

- Processes (`process`): `^\s*(import|from)\s+([\w.]+\s*,\s*)*(subprocess)\b`, `\bsubprocess\.`,
  `\bos\.(system|popen|fork|exec\w*|spawn\w*|kill|killpg|getpgid|setsid|wait\w*)\(`, `\bpexpect\b`,
  `\basyncio\.create_subprocess_`, `^\s*(import|from)\s+([\w.]+\s*,\s*)*(multiprocessing)\b`, `\bmultiprocessing\.`,
  `\bProcessPoolExecutor\b` (process start methods differ: `spawn` on macOS, `fork` on Linux)
- Platform checks (`platform-check`): `\bsys\.platform\b`, `^\s*(import|from)\s+([\w.]+\s*,\s*)*(platform)\b`,
  `\bplatform\.`, `\bos\.name\b`, `\bos\.uname\(`
- POSIX-only modules (`posix-module`):
  `^\s*(import|from)\s+([\w.]+\s*,\s*)*(signal|fcntl|termios|pty|tty|resource|pwd|grp|select)\b`, `\bsignal\.`,
  `\bos\.sched_\w+\(` (Linux-only scheduler calls), `\bAF_UNIX\b` (Unix sockets: 104-byte path limit on macOS)
- Home and temporary directories (`home-or-temp`): `^(?=.*(environ|getenv|setenv|putenv|delenv)).*\bHOME\b`,
  `\bexpanduser\(`, `\bPath\.home\(`, `\bTMPDIR\b`, `^\s*(import|from)\s+([\w.]+\s*,\s*)*(tempfile)\b`, `\bgettempdir\(`
- Filesystem operations beyond joining paths (`filesystem`):
  `\bos\.path\.(realpath|abspath|samefile|islink|ismount|expanduser|getmtime|getctime|getatime|exists|lexists|isfile|isdir|getsize)\(`,
  `\bos\.(chmod|chown|lchown|symlink|link|readlink|rename|replace|scandir|listdir|walk|stat|lstat|access|getcwd|chdir|umask|statvfs|makedirs|mkdir|remove|unlink|rmdir|removedirs)\(`,
  `^\s*from\s+os(\.path)?\s+import\b`, `^\s*(import|from)\s+([\w.]+\s*,\s*)*(shutil)\b`, `\bshutil\.`,
  `\.(resolve|absolute|samefile|is_symlink|symlink_to|hardlink_to|readlink|chmod|lchmod|stat|lstat|owner|iterdir|glob|rglob|walk|rename|expanduser|cwd|exists|is_file|is_dir|mkdir|unlink|rmdir|touch)\(`,
  `\.replace\(\s*([^,=()\s]|\([^()]*\))([^,=()]|\([^()]*\))*\)` (`Path.replace(target)` with one positional argument)
- Keychain and launcher code (`keychain-or-launcher`): `keychain` (any case), `\bfind-generic-password\b`,
  `\bsandbox_executor\.launcher\b`, `^\s*from\s+\.+launcher\b`

Content larger than 1 MiB, not UTF-8 or unreadable is sensitive (`unreadable-content`). A pattern inside a string or a
docstring still matches: a false "sensitive" only costs one macOS run.

### What stays neutral

Every other file: markdown, JSON and JSONL, YAML outside `.github/`, TOML other than `pyproject.toml`, templates, and
Python without a match. Neutral on purpose, and so part of the accepted risk below: pure joining and naming
(`os.path.join`, `basename`, `dirname`, `splitext`, `PurePath`, the `/` operator, `.name`, `.suffix`, `.parent`), plain
content I/O (`open`, `read_text`, `write_text`, `read_bytes`, `write_bytes`), thread pools, `AF_INET` sockets,
`str.replace`, `datetime.replace(tzinfo=...)` and `re.Match.group`.

### Reading the gate output

The gate prints one decision line and, on a skip, the sentence of its skip rule. The same lines go to the step summary.
A character that is not printable is shown as `?`.

```text
macos-relevance-gate: skip (merge-queue-only): pull_request
The macOS legs are skipped: on pull requests and pushes to main they are left to the merge queue; add the 'ci-macos' label or start the workflow manually to force them.
```

```text
macos-relevance-gate: run (full-run-event): merge_group
```

A replay prints one line per changed file with its verdict, status letter and path (and, for a rename, the old path),
and for a sensitive file the side (`new` or `old`) and the reason:

```text
macos-relevance-gate: run (sensitive-content): pkg/plain.py (old: process `import subprocess`)
  sensitive R pkg/plain.py <- pkg/runner.py  old:process `import subprocess`
```

### Forcing the macOS leg

- Add the `ci-macos` label to the pull request. The label is in `RESULT_AFFECTING_LABELS`, so labelling starts a new
  run, the bookkeeping gate runs on the label event and the relevance gate then sees the label.
- Start the workflow by hand (`workflow_dispatch`).
- Enqueue the pull request in the merge queue: every merge group runs the macOS legs in full.

A re-run of a pull-request or main-push run does not force the legs; it skips again.

### Interaction with the bookkeeping gate

Every expensive step ("Install uv", "Run unit tests", "CI Timing Gate (compare with main)" and `Full run completed`)
carries both guards: `steps.bookkeeping.outputs.skip != 'true' && steps.macos_gate.outputs.skip != 'true'`, where
`macos_gate` is `true` only on a macOS leg that the `macOS gate` job skipped. Both are written with `!= 'true'`, so a
missing output runs the step. A relevance skip leaves `Full run completed` skipped, so the bookkeeping gate never counts
such a run as a real success; on a later bookkeeping-only push it finds no real success to rely on, says "run", and the
relevance gate decides again.

### Timing

A skipped leg runs on `ubuntu-latest` and reports success within about a minute. It runs neither "CI Timing Gate
(compare with main)" nor any record step, so it records no timing sample and cannot fail the CI timing gate. On a push
to `main` the unit job's "Upload timing record" step only fails on a missing file when
`steps.macos_gate.outputs.skip != 'true'`, so a skipped macOS leg uploads no timing record instead of failing on a
missing one. Since the gate skips the macOS legs on every push to `main`, the step also uploads on the daily `schedule`
run, which always runs them in full: that run supplies the macOS timing baselines.

### Replay

`python3 -m scripts.macos_relevance --replay-commit <sha>` judges one commit against its first parent as an unlabelled
pull request, and `--replay-range <range>` prints one table row per squash-merged pull request (subject ending in
`(#N)`). Both apply the per-file rules above and need no `GITHUB_*` variable. Over the 62 pull requests merged into
`main` from #241 to #314 the rule would have skipped the leg on 1: flow code and its tests use `subprocess`,
`Path.resolve`, `shutil` and `tempfile` almost everywhere.

### Limits and accepted risk

- A macOS-only break is first seen in the merge queue: the pull request's own macOS checks skip and pass, and the merge
  group that runs the legs in full catches it before it reaches `main` and blocks that group. Add the `ci-macos` label
  to see such a break on the pull request itself.
- A push to `main` skips the macOS legs, so a break that only the merged order of several groups produces surfaces in
  the daily scheduled run.
- The replay's per-file rules have their own blind spot: a file judged neutral (for example plain `open` on a path whose
  case differs) can still break on macOS; extend the patterns here and in `scripts/macos_relevance_patterns.py` when the
  replay is used to study such a break.
- Skipped legs appear as very short points in the CI duration report.
- In the merge queue a non-head entry of the build window also skips the macOS legs; see "Merge Queue Head" below.

## Merge Queue Head

GitHub builds each merge-queue entry on a tree that holds every earlier entry, so the last entry of the build window
tests the changes of all earlier entries. `scripts/merge_queue_head.py` uses this to run the macOS legs once per build
window instead of once per entry. It runs only on `merge_group`, as the second step of the composite action
`.github/actions/macos-relevance-gate` in each `macOS gate` job, and its `skip` is OR-ed with the macOS relevance gate's
`skip`, so a skip from either one redirects the macOS legs to `ubuntu-latest`, where they keep their check names and end
green. Pushes, the daily schedule, manual runs and pull requests never run it and decide exactly as before. It uses the
standard library only and runs on the runner's own `python3`.

### How the head is found

The script reads `repository.mergeQueue(branch).entries` (each entry's `position`, `state` and `headCommit.oid`) over
GraphQL with the job's token, finds its own entry by the event's `merge_group.head_sha`, and skips only when an entry
with a higher position is `AWAITING_CHECKS` or `MERGEABLE`: that entry's tree holds this one and runs the macOS legs.
Entries that are still `QUEUED` (outside the build window, no head commit yet) never cause a skip, so an entry that
joins later can at worst add one macOS run.

### Rules

- `not-merge-group`: the run is not a merge-queue run; the step does not run there, and the script answers run without a
  lookup.
- `head-of-window`: no later entry is building, so this entry is the last of the build window and runs the macOS legs.
- `entry-not-found`: no entry's head commit matches this run's head commit, so the legs run.
- `lookup-failed`: the lookup failed (no token, network or HTTP error, a GraphQL `errors` answer, a malformed answer, or
  any other error); the detail is the error class only, and the legs run.
- `later-entry-building`: a later entry is `AWAITING_CHECKS` or `MERGEABLE` and runs the macOS legs on a tree that holds
  this entry, so this entry's macOS legs skip.

### Reading the gate output

The script prints one decision line and, on a skip, one sentence. If the script cannot start, the action prints a
warning and the legs run.

```text
merge-queue-head: skip (later-entry-building): entry 2 is in the tree of entry 5 (AWAITING_CHECKS)
A later entry, built on a tree that holds this one, runs the macOS legs; this entry's macOS legs run on ubuntu-latest with their expensive steps skipped.
```

```text
merge-queue-head: run (head-of-window): entry 5
```

### ALLGREEN and HEADGREEN

Under today's `ALLGREEN` merging strategy (build concurrency 5) every entry still needs its own green checks: the
non-head entries get them from the `ubuntu-latest` redirect, and only the last entry of the build window runs the macOS
legs. Under a later `HEADGREEN` ruleset the head's green run merges the whole group. The script reads no ruleset field
and is correct under both; switching the ruleset is a separate maintainer step.

### Accepted risk

- A skipped entry can merge without any macOS run when every later entry leaves the queue.
- Under `ALLGREEN` a skipped entry may merge before the last entry's macOS run ends.
- The daily scheduled macOS run on `main` catches such a break (maintainer decision, 2026-12-10).
- Every lookup failure runs the legs, so the worst case of a broken lookup is today's behaviour.

### Permissions

Each `macOS gate` job grants `contents: read`, `actions: read` and `pull-requests: read`. The action passes
`github.token` to the step as `GITHUB_TOKEN` through `env` only, and the script puts it only in the unredirected
`Authorization` header of one request to a fixed URL; it never prints it.

## CI Timing Regression Gate

`scripts/ci_timing_gate.py` stops a change that makes CI noticeably slower from reaching `main` unnoticed. It uses the
standard library only and runs on the runner's own `python3`.

### What is measured and where it is kept

- Each job's first step, "Record job start time" or "CI Timing Gate (Start)", writes `CI_TIMING_START` or
  `CI_JOB_START_EPOCH` to `$GITHUB_ENV`. The "Timing gate" or "CI Timing Gate (Check <= 5 min)" step near the end of the
  job measures from that timestamp, so the duration covers the first step to the gate step.
- On a push to `main` (and on a dispatch of `build-images.yml`) the gate runs in `record` mode: it writes the duration,
  job name, runner OS, commit and run id to `ci-timing/record.json`. Test jobs also record pytest's per-test durations
  from a JUnit report (`unit-report.xml`, `integration-report.xml`, `stress-report.xml`). The "Upload timing record"
  step then uploads the record as a workflow artefact named `ci-timing-<workflow>-<job>-<os>`, for example
  `ci-timing-test-unit-unit-ubuntu-latest`, kept for 30 days. The macOS unit shards pass `--job unit-shard-1` and
  `--job unit-shard-2`, so their records and baselines are kept per shard
  (`ci-timing-test-unit-unit-shard-1-macos-latest` and `ci-timing-test-unit-unit-shard-2-macos-latest`) and start cold
  for their first 5 `main` pushes. Records are never committed and are never a ledger.
- Each ubuntu shard has a record and a baseline of its own too, for example
  `ci-timing-test-unit-unit-ubuntu-shard-1-ubuntu-latest` and
  `ci-timing-test-stress-workspace-survival-shard-1-ubuntu-latest`; a canary shard has
  `ci-timing-test-stress-hermetic-canary-guard-shard-1-ubuntu-latest`. The first runs find no baseline, say so and check
  only the ceiling. The records of the time before the split (`ci-timing-test-unit-unit-ubuntu-latest`,
  `ci-timing-test-stress-workspace-survival-ubuntu-latest` and
  `ci-timing-test-stress-hermetic-canary-guard-ubuntu-latest`) are no longer compared with any job.
- On a pull request the gate runs in `compare` mode: it reads the last 5 records for the same artefact name from
  successful `main` runs with the job's `GITHUB_TOKEN` (`actions: read`) and compares against their median.

### Defaults and why

The thresholds are flags spelt out in every workflow command, so changing one is a committed edit to the workflow file:
`--runs 5 --tolerance 0.5 --min-delta 120 --ceiling 600`. The image build runs with `--ceiling 600`; the unit jobs, the
Workspace survival shards and the canary shards run with `--ceiling 900`.

- A job fails the relative check only when its duration exceeds the baseline median by more than 50 % AND by more than
  120 s, that is `duration > median * 1.5` and `duration - median > 120`.
- Every job also fails above its absolute ceiling, whatever the baseline — with one exception: the unit macOS legs, the
  Workspace survival shards, the canary shards and the image build pass `--ceiling-advisory true`, so their ceiling
  breach prints the advisory warning and exits 0 while the relative check still fails. The ubuntu unit shards pass
  `--ceiling-advisory false`. The hard ceiling stays the gate's default for every other caller, because the flag
  defaults to `false`.
- While fewer than 5 records exist (cold start, a new job, or records older than 30 days) the relative check is skipped
  and only the ceiling applies.

These values were calibrated on the 13 successful `main` pushes of 2026-10-24 to 2026-10-29. Replaying a rolling median
of the previous 5 runs, they flag exactly the real regressions: the unit slow-down at `e0dfd24` (`432 s` against a
median of `256 s` on Ubuntu, `609 s` against `218 s` on macOS), the stress spike at `fbd3b35` (`430 s` against `137 s`)
and the lasting stress step at `acb5dc0` (`278 s` against `156 s`), while the four most recent `main` runs pass. A
tighter `25 %` / `30 s` setting flagged six runs, including healthy noise: hosted runners are noisy (the hygiene job
alone ranged from 21 s to 46 s), which is why a minimum absolute delta is needed. The 600 s ceiling clears every job on
today's `main` (the largest of the last six runs of any job is 278 s) and would have failed the 682 s unit run on macOS.

### Reading the gate output

- `::notice::Cold start ...`: not enough baseline records; only the ceiling was checked.
- `Timing gate passed: ...`: the duration, the baseline median and the thresholds, all within limits.
- `::error::Timing regression ...` or `::error::Job took ... above the 600 s ceiling`: the job failed the gate.
- `::warning::Job took N s, above the N s ceiling. The ceiling is advisory for this job, so the gate does not fail.`:
  the unit macOS legs, the Workspace survival shards, the canary shards and the image build make their ceiling advisory,
  so a breach prints this warning and exits 0; the relative check still fails those jobs. Every other caller keeps the
  hard ceiling.
- `::warning::Timing regression accepted by the 'timing-regression-accepted' label ...`: a relative failure was
  overridden (see below).
- `::warning::Could not fetch the timing baseline ...`: the GitHub API or an artefact could not be read; the gate treats
  this as a cold start, so an API outage never blocks a pull request.

Test jobs also print a per-test report on every pull-request run, and the gate writes it to the job summary. It lists up
to 10 tests (`classname::name`) whose time grew by more than 50 % and more than 5 s against their baseline median, with
the baseline median, the current time and the growth in seconds. The report is appended to a failure message but never
fails a job on its own.

A relative failure that the per-test report does not explain (no test listed) is most likely hosted-runner noise: re-run
the failed job first, and keep the label below for a deliberate slow-down.

### Accepting a deliberate slow-down

Add the `timing-regression-accepted` label to the pull request. The label event re-runs the pull-request workflows, and
the relative-check failure becomes a printed warning that names the label, so every override stays visible on the pull
request. The label still only overrides the relative check. The ceiling cannot be overridden by label: it changes only
through a committed edit to the `--ceiling` flag in the workflow file. That is also how to raise the ceiling for
`build-images.yml` if its multi-architecture build ever exceeds 600 s. The ceiling flag itself is advisory for the unit
macOS legs, the Workspace survival shards, the canary shards and the image build through their committed
`--ceiling-advisory true` edit; turning the advisory off is again a committed edit to the workflow file, never a label.

## CI Duration Report

`scripts/ci_durations.py` shows how long every CI job took over time, so a slowdown is visible as a trend with a link to
the commit that caused it. Where the timing gate fails one slow job, the report shows the history behind it. It uses the
standard library only and runs on the runner's own `python3` as `python3 -m scripts.ci_durations`, with focused sibling
modules: `ci_durations_api.py` (paginated REST access), `ci_durations_collect.py` (job records), `ci_durations_stats.py`
(baselines and ceilings), `ci_durations_html.py` and `ci_durations_svg.py` (rendering).

### What is collected

For every completed run created in the last N days (default 30), the script reads `actions/runs` and
`actions/runs/{id}/jobs?filter=all`, so jobs of earlier attempts are included. Runs of `ci-durations.yml` itself, runs
still in progress, skipped jobs and jobs that never started are left out. Per job it records:

- duration: `completed_at - started_at` of the job;
- queue time: `started_at - created_at` of the job, never below 0;
- conclusion: failed jobs (`failure`, `timed_out`) and cancelled jobs are kept and marked;
- run attempt: a job of attempt 2 or later is a re-run;
- head SHA, branch, event and runner OS (the job's first runner label, for example `ubuntu-latest`);
- PR number: the first pull request of the run whose base is this repository. The API lists no pull request for a run
  from a fork, so such points show the branch and no PR link;
- ref class: `main` for a push to `main`, `pr` for a pull-request head, `other` for everything else (dispatch and
  schedule runs, and pushes to branches other than `main`).

The baseline of a point is the median of the previous 5 successful `main` runs of the same workflow, job and runner OS
(the current point excluded), as the timing gate compares against `--runs 5`. It is empty while fewer than 5 exist. The
ceiling is read from the committed workflow file: the `--ceiling` flag of `scripts/ci_timing_gate.py`, or the
`max-seconds` input of a `ci-timing-gate` `phase: check` step (300 when omitted). Where neither is found, no ceiling is
shown.

### Outputs

The `ci-durations` artefact (kept for 30 days) holds:

- `ci-durations.html`: one self-contained page with no external assets and no script, so it opens offline. Each job and
  runner OS has a chart of duration over time: `main` points are circles, pull-request heads squares, other runs
  triangles, failures hollow red, cancelled jobs grey and re-runs ringed, with the rolling-median line, the dashed
  ceiling and a strip of queue time below run time. Every point links to its run and shows a tooltip; the table under
  each chart links every point to its run, commit and pull request.
- `ci-durations.json`: every point with the fields above plus `baseline_median` and `ceiling`, under
  `schema_version: 1`.

The job summary lists up to 10 jobs whose latest `main` duration is furthest above its baseline, with the median, the
delta, the ratio and the ceiling. The report never fails on a slow job: failing is the timing gate's role.

### Refreshing and reading it

- Wait for the daily run, or open the Actions tab, choose "CI Durations" and "Run workflow" (optionally with another
  number of days), or run `gh workflow run ci-durations.yml -f days=14`.
- Download the report with `gh run download <run-id> -n ci-durations` and open `ci-durations.html` in a browser.
- Run it locally from the repository root:
  `GITHUB_TOKEN=$(gh auth token) python3 -m scripts.ci_durations --repo OWNER/NAME --out-dir ci-durations`. Without a
  token it exits with an error and writes nothing: the report shows real data only.

Each run makes one request per 100 runs plus one per run for its jobs. `--max-runs` (default 500) keeps that well below
the `GITHUB_TOKEN` limit of 1000 requests an hour. When it, or the API's cap of 1000 results per listing, cuts the
window short, the report and the summary say so with a warning. Runs whose jobs cannot be read (for example once the
rate limit is hit) are merged into one warning that counts them and names the first five.

## Ledger Promotion

`promote-ledger.yml` runs `holon ledger promote` on `main`. The command appends the pending fragment rows under
`holon-knowledge/ledger/pending/` to the canonical ledgers, additions only, once enough root intents have fragments (see
[Promotion](../../docs/ledger_fragments.md#promotion)); a manual dispatch with `force` set promotes whatever the count.
The command places each promoted row by `created_at` between kept canonical rows instead of always appending at the end,
never moving an existing canonical row, so a late-merging flow's older fragment no longer leaves the committed ledger
out of `created_at` order and the normaliser check and the committed-ledgers test stay green. Held fragments (see
[Promotion](../../docs/ledger_fragments.md#promotion)) stay pending. The job then commits the result as
`holon-ledger-bot` on a new `holon-ledger-promote/run-<run id>` branch, pushes that branch and opens a pull request into
`main`. It never pushes to `main`, never merges and never enables auto-merge: the promotion lands through the normal
required checks and a human merge. Pending fragments are promoted by post-merge promotion pull requests; this scheduled
workflow is an optional fallback that runs only when `HOLON_LEDGER_BOT_TOKEN` is set. Both paths stay side by side and
nothing is retired.

- **Optional fallback without the secret.** The job-level environment carries `HOLON_LEDGER_BOT_TOKEN` from the
  repository secret. When it is empty, `Checkout pending ledger directory` performs a read-only sparse checkout of
  `holon-knowledge/ledger/pending` using the default `GITHUB_TOKEN`, and `Warn on missing bot token and pending backlog`
  counts pending `.jsonl` fragment files, emits a `::warning::` naming the backlog count, `HOLON_LEDGER_BOT_TOKEN`, that
  post-merge promotion pull requests promote pending fragments and that the scheduled run is an optional fallback when
  the secret is set, and writes the same warning to the job summary while skipping every later step without failing the
  run. The secret reaches only the job environment, the authenticated checkout `token` input and the `GH_TOKEN` of the
  `gh` steps (taken from the job environment), never a `run:` script, and no step prints it.
- **One promotion pull request at a time.** `Find an open ledger promotion pull request` lists the open pull requests
  into `main`. When one has a head starting with `holon-ledger-promote/`, it logs a `::notice::` naming that head and
  the run promotes nothing until it merges or closes, so two promotions never conflict on the canonical ledgers.
- **Schedule and dispatch only.** `promote-ledger.yml` has no `push` trigger, preventing per-merge cancelled run storms
  on `main` and ensuring the bot's own `chore(ledger): promote pending fragments [ledger-promote]` commit never
  re-triggers the workflow. Runs remain serialised in the `promote-ledger` concurrency group with
  `cancel-in-progress: false`, so no run is killed mid-push.
- **Ledger paths only.** Before committing, the `Fail on changes outside holon-knowledge/ledger/` step lists every
  changed, deleted and untracked path, with a rename counted under both names. It fails the run if any path lies outside
  `holon-knowledge/ledger/`, and logs "Nothing to promote" when nothing changed (below the threshold or no pending
  fragments). The commit stages `holon-knowledge/ledger` only.
- **A new branch per run.** Each run pushes its own `holon-ledger-promote/run-<run id>` branch; nothing is rebased or
  retried. A promotion pull request that went stale is closed by hand, and the next run opens a fresh one.
- **Timing gate.** When the secret is set, the job starts and ends with the CI timing regression gate (600 s ceiling).

`apps/sandbox-executor/tests/test_promote_ledger_workflow.py` pins these properties on a structural parse of the
workflow, and runs the `Commit the promotion and open a pull request` and finder steps in a temporary repository with a
local bare remote and a stand-in `gh`. It also runs the warning step against a temporary job summary. A live pull
request cannot be opened in CI, so the first run after a maintainer sets the secret is the real check.

### Maintainer-provided secret

- Create a fine-grained personal access token or a GitHub App installation token limited to this repository with
  `Contents: Read and write` and `Pull requests: Read and write`, and store it as the repository secret
  `HOLON_LEDGER_BOT_TOKEN` (Settings, "Secrets and variables", "Actions"). The workflow's own `GITHUB_TOKEN` stays
  read-only (`contents: read`) and never pushes. Use such a token, not `GITHUB_TOKEN`, so the promotion pull request
  triggers the required pull-request workflows.
- The token needs no ruleset bypass: it pushes only `holon-ledger-promote/` branches, and the promotion reaches `main`
  through the required status checks and a human merge.
- Start the first enabled run by hand ("Run workflow" on "Promote Ledger", or `gh workflow run promote-ledger.yml`) and
  watch it. If the promotion pull request gets no checks, re-run them or switch the secret to a token whose pull
  requests trigger workflows. Deleting the secret disables the scheduled fallback again; post-merge promotion pull
  requests keep promoting pending fragments.

## Branch Protection Status Checks

Repository maintainers configuring branch protection rulesets on `main` should require the following status checks:

- `Test - Hygiene / hygiene (ubuntu-latest)`
- `Test - Unit / unit (ubuntu-latest)`
- `Test - Unit / unit (macos-latest, shard 1 of 2)`
- `Test - Unit / unit (macos-latest, shard 2 of 2)`
- `Test - Integration / integration (ubuntu-latest)`
- `Run Make / build (ubuntu-latest)`
- `Run Make / build (macos-latest)`

The two macOS unit shards replaced the former `Test - Unit / unit (macos-latest)` check; maintainers must update the
ruleset when the sharded workflow merges, or the old check stays "Expected" and blocks merges. The `macOS gate` jobs
(`Test - Unit / macOS gate` and `Run Make / macOS gate`) need not be required: a failed gate job runs every leg in full.
The ubuntu shard jobs (`unit-shard (...)` and `Workspace survival shard (...)`) need not be required either: the roll-up
jobs carry the names of the checks and fail when a shard does. The `Hermetic canary guard (...)` shards are not required
and have no roll-up.

## Composite Actions

- `.github/actions/ci-timing-gate/action.yml`: Encapsulates job timing gate initialization (`phase: start`) and runtime
  budget enforcement (`phase: check`). It provides standardized execution timing across workflows:
  - **Inputs:**
    - `phase`: (required) Specifies execution phase, accepting strictly `start` or `check`.
    - `max-seconds`: (optional, default: `300`) Maximum allowable runtime budget in seconds.
  - **Prerequisites & Requirements:**
    - Calling workflows must execute `actions/checkout` before invoking this local composite action.
    - Check steps must specify `if: always()` to ensure budget enforcement and step summary recording occur even upon
      prior step failure.
- `.github/actions/bookkeeping-gate/action.yml`: Asks `scripts/ci_bookkeeping_gate.py` whether the job may skip its
  expensive steps (see "Bookkeeping-Only Push Gate" above). It never fails a job: when the script cannot run, the action
  prints a warning and the full job runs.
  - **Inputs:**
    - `job-name`: (required) The job's base name as the jobs API shows it, without the matrix part, for example `unit`
      or `Workspace survival shard`.
    - `os`: (optional, default: empty) The value that tells the matrix leg apart among the values of its job name: the
      runner label, for example `ubuntu-latest`, or `shard N of M` for a unit, survival or canary shard. A `macOS gate`
      job passes the value of the macOS leg it decides, such as `shard 1 of 2` or `macos-latest`.
  - **Outputs:**
    - `skip`: `true` when the job may skip its expensive steps, `false` in every other case.
  - **Prerequisites & Requirements:**
    - Calling workflows must execute `actions/checkout` before invoking this local composite action, and the step needs
      `id: bookkeeping`; in a `macOS gate` job each leg's step has its own id, such as `bookkeeping_shard_1`.
    - The job must grant `actions: read` and `contents: read`.
    - Guards are written as `steps.bookkeeping.outputs.skip != 'true'`, never as `== 'false'`, so a missing output runs
      the step. A step that must also run after a failure combines both:
      `if: always() && steps.bookkeeping.outputs.skip != 'true'`.
- `.github/actions/macos-relevance-gate/action.yml`: Asks `scripts/macos_relevance.py` whether the macOS legs may skip
  their expensive steps (see "macOS Relevance Gate" above), and on `merge_group` only also asks
  `scripts/merge_queue_head.py` whether a later merge-queue entry runs them (see "Merge Queue Head" above); the output
  is `true` when either says skip. It calls no git; on `merge_group` it makes one GraphQL read. It never fails a job:
  when a script cannot run, the action prints a warning and the legs run.
  - **Inputs:** none; the relevance script reads `GITHUB_EVENT_NAME` and the pull request's labels from the event file.
    The queue step receives `GITHUB_TOKEN` from `github.token` through its `env` and sends it only in the
    `Authorization` header.
  - **Outputs:**
    - `skip`: `true` when the leg may skip its expensive steps, `false` in every other case.
  - **Prerequisites & Requirements:**
    - Calling workflows must execute `actions/checkout` before invoking this local composite action, and the step needs
      `id: macos_relevance`.
    - The job must grant `contents: read`, `actions: read` and `pull-requests: read`.
    - Guards are written as `steps.macos_relevance.outputs.skip != 'true'`, never as `== 'false'`, so a missing output
      runs the step.

## Standards Alignment

All workflows in this repository conform to the standard Holon modular CI/CD architecture derived from
[`agentic-knowledge-base/.github`](https://github.com/thomashan/agentic-knowledge-base/tree/main/.github).
