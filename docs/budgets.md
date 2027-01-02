# Turn and Stage Budgets

A single runner turn on a local model used to be able to run without any bound, and a pipeline stage had no ceiling at
all. Holon now bounds both, preserves whatever partial work exists when a budget fires, and leaves an auditable ledger
action whenever a budget failure is not recovered.

The implementation lives in `apps/sandbox-executor/src/sandbox_executor/budgets.py` (configuration, timers, summary
lines) and `apps/sandbox-executor/src/sandbox_executor/turns.py` (turn supervision, salvage, resume and the ACT-BUDGET
record). The incremental artefact protocol these budgets rely on is described in
[Creating a Plan in Sandbox](sandbox/create_plan.md#incremental-plan-artefact) and
[Running Execution via Docker](sandbox/execute_plan.md#incremental-execution-notes).

## Budgets and defaults

The defaults are the real measurements recorded during the artefact, turn and model-envelope work. They are not derived
from synthetic throughput data, and the tests that exercise them use injected clocks only to drive control flow.

| Budget                | Default                                       | Variable                                      | Bounds                                                                                                                                              |
| --------------------- | --------------------------------------------- | --------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Turn                  | 3600 s                                        | `HOLON_TURN_TIMEOUT_SECONDS`                  | One assistant response (see below), not a process.                                                                                                  |
| Stall                 | 90 s (300 s for long-thinking models/runners) | `HOLON_TURN_STALL_SECONDS`                    | Silence within a streaming turn; capped by finite `HOLON_TURN_TIMEOUT_SECONDS`, overridden by explicit `HOLON_TURN_STALL_SECONDS`; `0` disables it. |
| Intent stage          | 10 min                                        | `HOLON_STAGE_BUDGET_INTENT_MINUTES`           | The intent stage.                                                                                                                                   |
| Plan stage            | 35 min                                        | `HOLON_STAGE_BUDGET_PLAN_MINUTES`             | The plan stage, including the resume turn.                                                                                                          |
| Execute stage         | 45 min                                        | `HOLON_STAGE_BUDGET_EXECUTE_MINUTES`          | The execute stage, including the executor container's own test run.                                                                                 |
| Review iteration      | 120 min                                       | `HOLON_STAGE_BUDGET_REVIEW_ITERATION_MINUTES` | Each review-loop iteration.                                                                                                                         |
| Calibration stage     | 10 min                                        | `HOLON_STAGE_BUDGET_CALIBRATION_MINUTES`      | The calibration stage.                                                                                                                              |
| Review CI wait        | 1800 s                                        | `HOLON_REVIEW_CI_WAIT_SECONDS`                | Waiting for pending CI checks; separate from the review iteration.                                                                                  |
| Stage ceiling (exact) | (unset)                                       | `HOLON_STAGE_BUDGET_SECONDS`                  | Replaces every per-stage value above, in seconds.                                                                                                   |

The turn timeout and every stage variable also accept `unlimited` to remove that ceiling; see
[Unlimited budgets](#unlimited-budgets).

For every other `HOLON_*` variable, with its type, default and unset or invalid handling, see
[environment_variables.md](environment_variables.md).

`HOLON_REVIEW_CI_WAIT_SECONDS` is in seconds, not minutes, and is not part of `HOLON_STAGE_BUDGET_SECONDS`: the wait
backs off from 15 s to a 120 s ceiling and ends once no check is pending or one has failed (the Stage 5 final-head check
keeps waiting while a check has failed, so it can name every failed check); `0`, negative and non-numeric values are
invalid and keep 1800 s, and the budget applies per wait (see
[CI wait budget and outcomes](git_flow.md#ci-wait-budget-and-outcomes)). The Stage 5
[final-head CI check](git_flow.md#final-head-ci-check-stage-5) draws on the same budget; Stage 5 is exempt from the
over-budget downgrade, so an overrun there is logged; a red final head still ends Stage 5 as `failed`.

`HOLON_BASE_CI_RED_WAIT_SECONDS` (default 3600 s) bounds how long a started or resumed `holon flow` waits before Stage 3
while CI on its base is red. The flow reads the base every 120 s, logs the failing check and its run each time, and goes
on by itself once the base is green; after the limit it exits with a non-zero code and the reason. `0` refuses at once.
A flow with `repairs_base` does not wait, and a sub-intent on a red plan branch is held as before. During the wait the
record `waiting-<slug>.json` beside the checkpoint holds the reason and the start time, and `holon watch-slots` shows
the slot as `waiting`. The wait is credited to the stage timer.

`HOLON_STAGE_BUDGET_SECONDS` is meant for handing one exact ceiling to a single sandbox role; set it only for that
container, because wherever it is set it applies to every stage. The host does this itself: while `holon flow` runs a
timed stage (intent, plan, execute or calibration; `PipelineEngine.timed_execute_stage`), that stage's timer is the
active host stage timer (`budgets.active_stage_timer`), and every role container started through
`cli.run_docker_container` during the stage (the flow dispatches Stages 1-3 through `cli.dispatch_role_agent`, which
calls it) receives `HOLON_STAGE_BUDGET_SECONDS` set to the stage's remaining time minus
`budgets.CONTAINER_OVERHEAD_AND_HOST_CHECKS_MARGIN_SECONDS` (60 s, at most a tenth of the stage budget), which covers
the container overhead (start-up, teardown and the push after the agent stops) and, in the execute stage, the host's
post-dispatch checks (execution-branch discovery and the empty-diff guard), floored to whole seconds and never less than
1 s. The container's own stage ceiling therefore fires before the host's, and the host ceiling stays the stage budget
itself. The handed-down value replaces a forwarded host value; outside a timed stage (a standalone `holon plan` or
`holon execute`) nothing is added. The review stage is excluded because its ceiling is one review-iteration budget per
iteration, and the review loop starts no role container. Non-numeric, non-finite, zero or negative values, and values
above `budgets.MAX_BUDGET_SECONDS` (7 days, checked after the minute variables are converted to seconds, so `1e308`
minutes cannot overflow to an infinite budget), are ignored with a warning that names the variable, never the value, and
the default is kept (except that `HOLON_TURN_STALL_SECONDS=0` is accepted and disables stall detection); an invalid
`HOLON_STAGE_BUDGET_SECONDS` is ignored, so the per-stage budgets apply. Out-of-range values are rejected, never
clamped, so no `inf`, `nan` or absurd value reaches the timers, the summary lines or the handed-down
`HOLON_STAGE_BUDGET_SECONDS`. "No ceiling" is only ever expressed as the `unlimited` sentinel and carried internally as
`None`, never as `inf`. The model-envelope integers (`HOLON_LOCAL_CONTEXT_WINDOW`, `HOLON_CONTEXT_RESERVE_TOKENS`) are
rejected the same way above 2147483647, but as a configuration error that stops the run, because a wrong envelope cannot
fall back to a safe default. All of these variables start with `HOLON_`, so the host CLI forwards them into the sandbox
container automatically. `holon doctor` prints the effective values.

> [!NOTE] A turn is a single assistant response, not a runner process. One `claude -p` or `pi -p` invocation performs a
> whole plan or execution as many responses and legitimately runs for tens of minutes (31.4 min for a real planner run),
> so the runner process as a whole is bounded only by its stage ceiling and the stall window. The process's own elapsed
> time is never compared with the turn budget.

### Unlimited budgets

Set a budget variable to `unlimited` to run without that ceiling, instead of a large magic number such as `10080`
minutes. The sentinel is case-insensitive and whitespace-trimmed (`UNLIMITED` and a padded `Unlimited` both work); any
other word, and the literal `inf`, `nan` or `Infinity`, is still rejected with a warning and the default is kept. Unset
or blank still means the default.

- **Accepted by:** the five stage-minute variables
  (`HOLON_STAGE_BUDGET_{INTENT,PLAN,EXECUTE,REVIEW_ITERATION,CALIBRATION}_MINUTES`), `HOLON_STAGE_BUDGET_SECONDS` (every
  stage becomes unlimited) and `HOLON_TURN_TIMEOUT_SECONDS`.
- **Not accepted by:** `HOLON_TURN_STALL_SECONDS`, which already uses `0` to disable stall detection, and
  `HOLON_REVIEW_CI_WAIT_SECONDS`.
- **Containers:** an unlimited host stage hands `HOLON_STAGE_BUDGET_SECONDS=unlimited` down to its role containers,
  which parse it with the same rules, so the container's own per-stage default cannot fire. A container from an older
  image that does not know the sentinel ignores it as "not a number" and keeps its per-stage default, so it fails safe.
- **Turn supervision:** with `HOLON_TURN_TIMEOUT_SECONDS=unlimited` the turn budget never fires. Stall detection still
  does: a streaming runner keeps the `HOLON_TURN_STALL_SECONDS` window, and a non-streaming runner gets
  `max(HOLON_TURN_STALL_SECONDS, 3600)` (the default turn timeout) instead of an unbounded silence window.
- **Warnings:** every variable set to `unlimited` logs a `WARNING` naming it, and `holon flow` logs
  `WARNING: Stage '<stage>' runs with no wall-clock ceiling ...` when an unlimited stage starts. When the turn timeout
  is `unlimited`, `HOLON_TURN_STALL_SECONDS=0` and at least one stage is unlimited, nothing can stop a hung agent in
  those stages: `load_budgets` logs this at `ERROR` level and `holon doctor` prints it as a `WARNING:` line. The
  combination is warned about, not refused, so legitimately long local-model runs keep an escape hatch; the risk is
  impossible to miss rather than impossible to choose.
- **Output and ledger:** the summary line reads `execute: ok (73.2 min / unlimited)`; `holon doctor` prints, for
  example, `budgets turn=unlimited stall=90s ... execute=unlimited ...` (and `stage_override=unlimited` when
  `HOLON_STAGE_BUDGET_SECONDS` is set to it). The execution summary row records `budget_seconds: null` with
  `budget: "unlimited"`, and the flow stage payload carries `stage_budget: "unlimited"` (see
  [Ledger Schema](ledger_schema.md)).

## Turn supervision

Agent turns are started with `start_new_session=True`, so each agent leads its own process group. Reader threads drain
stdout and stderr continuously, so an agent can never block on a full pipe. A turn counts as live while any of these
change:

- streamed stdout or stderr output (partial lines count); thinking, tool-call, and keep-alive stream events register
  liveness (tool-call events also close the response boundary like descendant tool CPU progress, while thinking and
  keep-alive events refresh liveness without collapsing a long-thinking turn into a short text-streaming stall window or
  weakening the turn and stage ceilings);
- the size or modification time of the artefact being written (`plans/I-.../P-*.md` or `executions/E-*.md`);
- for executor turns, the newest file modification time in the working tree (scanned at most every 15 s, skipping
  `.git`, `.venv` and `node_modules`), because an executor edits many files besides its notes;
- _tool progress_: at least 0.5 s of CPU time consumed between two samples (taken every 10 s, so 5 % of one core) by the
  runner's descendant processes, excluding the agent's own CPU: that of the runner and, for wrapper CLIs, of the agent
  binary the wrapper spawns as its direct child. In `holon/agent-codex`, `codex` is a Node script that spawns the native
  `codex` binary, which runs the model loop and parents every tool, so a direct child named `codex` is treated like the
  runner (only the CPU of the tools it has reaped counts); the list of such names is `WRAPPED_AGENT_PROCESS_NAMES` in
  `turns.py`. Descendants are every process below the runner in the parent tree plus anything left in its process group.
  On Linux each sampled process also carries the CPU of the children it has already reaped (`cutime` and `cstime` in
  `/proc/<pid>/stat`, for the runner and every descendant), so a tool made of many short processes (a shell loop of
  quick commands, `make`, pre-commit hooks) counts through its still-running parent. The process table is still read
  once per sample.

The runners print nothing per response, so a single response is observed through its side effects: each change of the
artefact (or, for executor turns, of the working tree) closes the current response. A tool call is not an assistant
response either: while the runner waits on a tool (`uv run pytest`, `uv sync`), nothing is written and a non-streaming
runner prints nothing, yet the tool's runtime must not be charged to the turn. Tool progress is therefore treated
exactly like an artefact change: it resets the turn clock and the stall clock and closes the current response. The three
budgets are checked as follows:

- **Turn** fires when no artefact or tree change and no tool progress has happened for `HOLON_TURN_TIMEOUT_SECONDS`.
  Streamed output keeps a turn out of the stall window but does not end a response, so a model streaming one degenerate
  response without writing anything is still stopped. Without a watched artefact or tree no response boundary is
  observable and the turn budget is not applied.
- **Stall** fires when nothing at all (no output, no artefact or tree change, no tool progress) has happened for the
  stall window. The window is `HOLON_TURN_STALL_SECONDS` only once the runner has streamed text output in the current
  response (since the last artefact, tree, tool-call, or thinking boundary); otherwise it is
  `max(HOLON_TURN_STALL_SECONDS, HOLON_TURN_TIMEOUT_SECONDS)`, or `max(HOLON_TURN_STALL_SECONDS, 3600)` when the turn
  timeout is `unlimited`. When unset, `HOLON_TURN_STALL_SECONDS` defaults to `90` s (`300` s for long-thinking models,
  runners, high effort, or active reasoning modes, and `600` s for `claude-fable`, capped by a finite
  `HOLON_TURN_TIMEOUT_SECONDS`). For reviewer turns started through `run_ensemble`, up to `10` changed paths in the diff
  under review (counting both inlined sections and paths omitted by the diff size cap) keep the per-model default, and
  each further path adds `20` s, capped by a finite `HOLON_TURN_TIMEOUT_SECONDS` or `3600` s when `unlimited`. An
  explicit `HOLON_TURN_STALL_SECONDS` (including `0`) always wins. Once per pass, the flow log states the resolved stall
  budget, the changed-path count, and whether `HOLON_TURN_STALL_SECONDS` set it. When a reviewer turn is cut by the
  stall, turn, or stage budget, up to `64` KiB of its redacted unfinished report and the tail of its agent output are
  saved into `holon-reviewer-results/iter-<n>/reviewer-<i>.json` in the worktree git directory and named in the log; the
  reviewer stays `FAILED`, never counts as a verdict, and is dispatched again on resume. When every reviewer in a pass
  stalls, `stall_guard` records the effective diff-sized budget and path count, and a `--checkpoint` resume on the same
  head is refused only when the effective budget for the current diff would be unchanged. Stall `BudgetBreach` messages
  name the stall budget and `HOLON_TURN_STALL_SECONDS`.
- **Stage** fires when the stage ceiling is reached, however much progress the process is making.

The stall window only means something for a runner that can signal liveness mid-response. The default runners
(`claude -p` and `pi -p` in text mode) print nothing until they exit, so for them the stall clock and the turn clock are
the same clock; applying the 90 s stall window would make it the real per-response limit and kill a legitimate
local-model response or extended-thinking prefill (the 3600 s (1 hour) default accommodates extended-thinking and
deep-reasoning prefill as well as full local-model responses). The effective limits are therefore:

| Runner behaviour in the current response  | Watched artefact or tree | Silence limit                        |
| ----------------------------------------- | ------------------------ | ------------------------------------ |
| Silent (non-streaming runner, or prefill) | Yes (plan, execute)      | Turn budget, 3600 s (`turn` fires)   |
| Silent                                    | No                       | `max(stall, turn)`, 3600 s (`stall`) |
| Has streamed output                       | Either                   | Stall window, 90 s (`stall`)         |
| Streams output but never writes           | Yes                      | Turn budget, 3600 s (`turn` fires)   |

A tool call that is still busy when the response clock would otherwise run out is the normal executor path: the prompt
asks the agent to run the verification suite before its final `## Tests Run` write, and this repository's suite takes
about 190 s on a developer host and longer in a container. With tool progress, a 190 s test run inside a turn is not a
breach, while a runner whose descendants are idle (or that has none) is judged exactly as above, so a genuinely idle or
degenerate runner still breaches the turn budget. Limits of the signal:

- a tool that is blocked without using CPU (a `sleep`, a network wait) does not count as progress;
- a busy tool is bounded only by the stage ceiling, so a tool that never finishes is stopped by the stage budget, not
  the turn budget;
- descendants are sampled from `/proc` in Linux containers and from `ps -A -o pid=,ppid=,pgid=,time=` on macOS; when
  neither is available, sampling is skipped and only artefact and tree progress count. No dependency is added;
- `ps` on macOS reports no CPU of reaped children, so there a descendant that starts and exits between two 10 s samples
  is not seen, and a tool made of many sub-second processes may still breach the turn budget;
- on Linux, when a sampled descendant exits and its parent reaps it, the CPU it had already used is counted once more
  through the parent, so a finished tool can register progress one extra time; an idle runner is not affected.

Any stdout or stderr output marks the current response as streaming, including a one-off warning a non-streaming runner
prints at start-up; that response is then held to the 90 s stall window until its first artefact or tree change.

When a budget fires, the supervisor sends `SIGTERM` to the agent's process group, waits a 10 s grace period, then sends
`SIGKILL`. It asserts first that the agent's process group differs from its own; if they were ever equal it signals only
the agent process, so the entrypoint and its salvage path always survive. The process group is also stopped when
supervision itself fails or is interrupted, and when the agent has exited but a descendant still holds its output pipes
open; in that case the group gets `SIGTERM`, then `SIGKILL` if the pipes are still held after a bounded wait, and the
output read so far is returned after a second bounded wait.

## Reviewer quota wait

When a reviewer fails on a quota whose message names a reset time, the review ensemble waits for it at most once per
ensemble if the wait is within `HOLON_REVIEW_QUOTA_WAIT_SECONDS` (default `900`; `0` disables the wait). The wait is
credited to the review stage timer, so it never counts against the stage ceiling.

Whether a reviewer's failure is a quota stop, which scope it has and when it resets is decided by the shared limit
classifier described under "Quota stop record" below; the reviewers keep no limit wording of their own. A reviewer turn
that exited `0` is never a quota stop, whatever its review text quotes.

## Quota stop record

When an agent runner is out of quota and the stage fails, the engine records a machine-readable quota stop so an outside
driver can resume the flow at the reset time or pick another model without reading the log. A quota stop first steps
down the runner's fallback ladder (see "Quota step-down" below); the record is written only when no lower rung is
available, or when the quota-failed runner is not the flow's own.

One classifier (`sandbox_executor/provider_limits.py`) decides what a provider limit message means for the launch and
resume probe, every running stage, the reviewers and calibration; none of them keeps a limit pattern of its own. It
answers whether the output is a limit stop, whether the limit covers one model or the whole account, and when it resets:

- A model limit steps down the ladder: a named model limit
  (`You've reached your Fable limit. Run /usage-credits to continue`), a spend limit that says to switch to another
  model (`You've hit your monthly spend limit. Switch to another model to continue.`), and a quota answer that names no
  scope.
- An account limit waits for the named reset and never tries another model: a session, daily or weekly limit
  (`You've hit your session limit - resets 5:40pm (Australia/Melbourne)`,
  `You've hit your daily limit - resets 9:05am (Australia/Melbourne)`, and the weekly limit worded the same way), an
  organisation or account spend limit (`You've hit your org's monthly spend limit. Resets Dec 7, 7pm (UTC)`), a credit
  balance that is too low, and antigravity's individual quota. This applies to every stage, calibration included: the
  shorter reviewer wait ceiling (`HOLON_REVIEW_QUOTA_WAIT_SECONDS`) does not govern calibration account limits. When no
  reset is named, the timezone is unknown or ambiguous, or the reset lies beyond `HOLON_LIMIT_WAIT_MAX_SECONDS` (default
  `3600`), the flow halts with a message instead of waiting.

A probe is judged one stream at a time, so a warning on standard error never hides a limit on standard output. When both
streams state a limit, the one that names its scope counts. The probe hands on, and stores in its cooldown, only the
text that states the limit; the launch reads the scope from that text.

A model limit may also carry a version in the name (for example `You've reached your Fable 5 limit` or
`Opus 4.6 limit`). A reset is read with its time zone, including dated forms (`Resets Dec 7, 7pm (UTC)`), weekday forms
(`resets Monday 9am`, resolved to the next such weekday) and unambiguous zone abbreviations (`AEDT`, `AEST`, `UTC`). The
date may stand before or after the clock, put the day or the month first and name the year
(`28 December 2026, 9am AEDT`, `2026-12-28 09:00 AEDT`), and the clock may carry seconds (`09:00:00 AEDT`). A zone may
follow a separator or a few words (`9am sharp AEDT`, `9am (AEDT, Melbourne)`, `9am Beijing Time`). A weekday or date may
also stand anywhere behind the clock in the same clause (`9am AEDT on Monday`, `9am AEDT for your org every Monday`),
and one that cannot be read (`9am AEDT on the 28th`, `28.12.2026`, `in three days`, `every other Monday`,
`9am tomorrow`) gives no reset time rather than an earlier one. A counter (`attempt 1/3`, `45/45 messages used`,
`on 3 models`) or a second limit later in the sentence (`weekly limit resets Monday 9am`) does not move the reset. A
reset that names no zone is taken as UTC; a zone that cannot be read, a zone named later on the line that was not used,
wording that only speaks of one (`your time`, `in the Sydney timezone`), a city without its region (`New_York`), or an
ambiguous abbreviation such as `IST` or `CST`, gives no reset time and reports the zone as unknown rather than reading
it as UTC. A relative reset may carry a decimal amount (`try again in 20.5s`) and may be written `Retry-After: 30`,
`retry after 30` or `retryAfter: 30`; a retry-after of `0` names a reset that is already due. A duration is a reset only
after reset wording such as `retry in`, `resets in`, `try again in` or `try again after`, so an elapsed time such as
`failed after 30s` names none.

Whether a failed turn or probe stopped on a limit is decided strictly by the runner's own structured error field (for
example Claude JSON `is_error`) or its final error line (plus the immediately preceding `AGY_ERROR:` / individual quota
lines when the final line is a standalone reset continuation). A turn that exited `0` is never a quota stop, and a limit
sentence quoted earlier in test output, a diff, a log or review text decides nothing even when it appears among the last
lines of error output before another error. In that error text any wording counts as a limit, except wording that only
mentions one: a quoted, asserted or reviewed limit sentence, a name such as `check_rate_limit` or `test_x[rate_limit]`,
a code comment such as `429 # too many requests`, a limit followed by words such as `test`, `header`, `message` or
`is what`, or one of three sentences about a limit. These are a limit directly followed by branch, path or case and a
form of be or have (`Quota exceeded branch is untested`); a limit directly followed by error or response, a form of be
and a word such as swallowed or ignored (`Rate limit errors are swallowed`); and `too many requests` that are sent or
made by the, a or an sender (`Too many requests are sent by the poller`), unless the sender is an account, organization,
project, user or workspace. Other wording behind a limit counts as a limit, also when it reads like prose about code. An
error label that names the failed work (`Review failed:`, `Failed to load the diff:`) still states a limit, while one
whose words introduce a quote (`Failure in the review text:`) only mentions it. The model's own last reply line counts
only when it opens like a provider message. Scope and reset come from the opening line of the error field and a reset
line directly below it, so a limit sentence quoted further down changes neither. Whether a stored ledger failure row
counts as an infrastructure failure in calibration is decided only by engine-recorded limit-stop markers (`quota_park`,
`limit_wait`, `parked_quota`) or the engine's own rendered quota/infrastructure causes, never by limit wording found in
free-text failure summaries. The engine's `PR create failed for` cause is such a cause when GitHub answered with
`API rate limit exceeded`, a `secondary rate limit` or HTTP `429`, and so are the engine's own log lines
`Account limit: <agent> / <model> is stopped by a limit that covers the whole account` and
`Model limit: <agent> / <model> is out of quota (...)`.

A sign-in failure in the error text outranks a limit named beside it, for a stage turn, a reviewer and the calibration
retry alike: the failure is an authentication failure, and nothing waits or steps down. A reply that only mentions a
sign-in does not hide a limit stop in the error text.

The record is written when:

- Stage 2 fails because the planner agent exited non-zero on a quota or a monthly spend limit without writing a usable
  plan. The planner's failure detail then reads `the planner agent exited with code <n> (quota (resets <time>))` or
  `the planner agent exited with code <n> (quota)`, ahead of the API-error and budget classifications; a usable plan
  still succeeds whatever the exit code.
- Stage 3 fails after reading an execution summary row whose summary carries the rendered quota cause: a recorded
  non-success status, the empty-diff guard, or a non-zero executor exit after the execution branch was adopted. The
  executor's summary then reads `Plan execution failed with exit code <n> (quota (resets <time>))` or
  `Plan execution failed with exit code <n> (quota)`; every other failure keeps
  `Plan execution failed with exit code <n>`.
- Stage 4 fails and at least one final reviewer verdict failed on a quota. The reviewer with the latest named reset is
  recorded; when no quota-failed reviewer names a reset, the first one is recorded.
- Stage 5 fails or waits on an account limit: with a named reset inside `HOLON_LIMIT_WAIT_MAX_SECONDS` it records
  `quota_park`, waits at most once per stage run (even when attempts name new relative resets) and resumes calibration
  without adding a duplicate ledger row or commit; beyond that window, or with no readable reset, it halts with
  `quota_park` and `limit_wait` markers (exiting with code `3` when beyond the window) so
  `--checkpoint ... --from-stage calibrate` can resume it. When the stopped attempt left a report change or a new
  `/calibrated` commit, a retry could write it twice, so the stage halts without waiting and its `limit_wait` status is
  `unsafe_retry`. The wait does not count against the stage budget.

The record is stored under the key `quota_park` in the payload of the failed stage result, which is saved in the flow
checkpoint. The stage also logs one line containing `parked_quota`, the exhausted runner and model and the resume time.

| field             | value                                                                  |
| ----------------- | ---------------------------------------------------------------------- |
| `status`          | always `parked_quota`                                                  |
| `stage`           | the stopped stage, `plan`, `execute`, `review` or `calibrate`          |
| `exhausted_agent` | the agent runner that ran out of quota                                 |
| `exhausted_model` | the model of that runner                                               |
| `reset_at`        | the named reset time, known to the minute; null when no reset is named |
| `resume_after`    | `reset_at` plus 60 seconds; null when no reset is named                |
| `unknown_zone`    | the zone as written; present only when the zone could not be read      |
| `recorded_at`     | when the stage recorded the stop                                       |

Every time is a UTC string in the form `YYYY-MM-DDTHH:MM:SSZ`. A null `reset_at` tells a named reset apart from true
exhaustion. When `resume_after` lies within `HOLON_LIMIT_WAIT_MAX_SECONDS`, the flow logs a `Usage limit:` line, waits
once for that reset and re-runs the stopped stage on the same runner and model. Otherwise the stage status stays failed
and the flow halts with a `Usage limit:` line that names the cause and how to resume. The `limit_wait` marker in the
stage payload carries the matching status:

| `limit_wait` status | the flow halts because                                                               |
| ------------------- | ------------------------------------------------------------------------------------ |
| `no_reset_time`     | the limit names no reset time, or names one in a time zone that could not be read    |
| `beyond_window`     | the reset lies beyond the window; the flow exits with code `3`                       |
| `repeated_reset`    | the same reset stopped the stage again after the wait                                |
| `unsafe_retry`      | the calibration attempt left a report change or a new `/calibrated` commit (Stage 5) |

A resume re-runs the stopped stage on the model the flow last stepped down to unless `--model` overrides it. Only the
cause the engine itself rendered is read, so a provider message the classifier does not recognise records nothing.

## Quota step-down

A runner may declare an ordered quota fallback ladder. When a stage's own runner stops on a quota, the stage records a
cooldown for the exhausted model, moves the flow to the next ladder model that has no active model cooldown and runs
again in the same stage:

| runner        | ladder, highest first                                                                             |
| ------------- | ------------------------------------------------------------------------------------------------- |
| `claude`      | `claude-fable-5-2`, `claude-opus-5-6`, `claude-opus-5-5`, `claude-sonnet-4-6`, `claude-haiku-4-5` |
| `antigravity` | `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`                                           |

Other runners declare no ladder, and a model that is not on its runner's ladder (an alias resolves to its canonical name
first) never steps down; both park at once.

A runner that lists its models (antigravity through `agy models`) only steps down to a rung that listing reported; when
the listing is unavailable the static ladder is used. A Stage 3 executor exit whose output names an unknown or invalid
model renders `(unknown model)` in its summary and is skipped like a quota stop: the model gets a cooldown, the stage
continues on the next rung with a `... is not recognised by the runner` log line, and when no rung is left the Stage 3
error names the unrecognised model. An account limit (a session, daily or weekly limit, an organisation or account spend
limit, a credit balance that is too low, antigravity's "Individual quota reached") is shared by every model of the
runner, so it renders as `quota (resets ...): account-wide`, logs one `Account limit:` line saying that no other model
is tried, and parks until the named reset on the same model instead of stepping down (see "Quota stop record" for the
wait and the halt). A model limit, and a quota stop that names no scope, steps down.

- Stage 2 re-dispatches the planner on the new model and adopts only a plan branch named with the new model code; a
  salvage branch pushed by the failed attempt is excluded.
- Stage 3 re-runs the stage as a resume, so the executor continues the failed attempt's partial work on the new model.
  Each attempt writes its own `executions.jsonl` summary row.
- Stage 4 re-runs the review loop only when the quota-failed reviewer is the flow's own runner, the PR is neither dirty
  nor missing its ref, the loop reported no error and no budget breach, and review iterations remain. The second run
  shares the remaining iteration budget.

Each step-down logs one `Quota step-down:` line naming the exhausted runner and model, the resume time (or the time zone
that could not be read, or that no reset time was named) and the replacement model, and appends one record to
`model_step_downs` in the stage payload, which the flow checkpoint keeps on success and on failure:

| field               | value                                                   |
| ------------------- | ------------------------------------------------------- |
| `exhausted_agent`   | the agent runner that ran out of quota                  |
| `exhausted_model`   | the model it ran out of quota on                        |
| `reset_at`          | the named reset time; null when no reset is named       |
| `resume_after`      | `reset_at` plus 60 seconds; null when no reset is named |
| `replacement_model` | the ladder model the stage continues on                 |
| `recorded_at`       | when the step-down happened                             |

Model cooldowns live beside the provider cooldowns in `~/.holon/preflight-cooldown/<provider>--<model>.json`, with the
model alias normalised so an alias and its canonical name share one file. The cooldown lasts until the named reset
(`reset_at - now`), capped at 3600 seconds, or 300 seconds when no reset is named; a capped rung may be tried once more
before its real reset and simply steps down again. A model cooldown stops only that model's pre-flight probe: a flow
launch or resume then continues on the next rung (see below), any other command refuses that model alone. A passing
pre-flight clears the model cooldown, and provider-wide cooldowns are unchanged.

### At launch and resume

`holon flow` applies the same ladder before the first stage runs. When the model a launch or a resume resolves is on its
runner's ladder and is out of quota, by an active model cooldown or by the pre-flight probe's answer, the flow continues
on the next rung that has no active model cooldown and the pre-flight probes that rung. The flow log gets the same
`Quota step-down:` line, standard error shows it at once, and every later stage runs on the replacement model. A probe
answer records the model cooldown; an active cooldown is left as recorded, so the launch never extends it. No
`model_step_downs` record is written, because no stage payload exists yet. The probe's answer is judged by the same
classifier as a running stage: the Fable limit and the monthly spend limit that says to switch to another model step the
launch down from `claude-fable-5-2` to `claude-opus-5-6`.

A quota answer that names no scope is treated as a model quota: the provider-wide cooldown the probe filed for it is
replaced by the model's own cooldown, and each remaining rung is probed once. When every rung gives that answer, the
launch refuses on the last rung and the provider-wide cooldown stays.

An account limit never steps the launch down. When the probe's answer, or the answer stored in an active provider-wide
cooldown, is an account limit that names a reset, and the reset plus 60 seconds lies within
`HOLON_LIMIT_WAIT_MAX_SECONDS`, the launch waits for it once: it logs one `Account limit:` line with the runner and
model, the seconds, the resume time and the window, sleeps, removes the provider-wide cooldown that answer recorded and
probes the same model again. A passing probe launches on that model with no step-down; an account limit that is still in
force after the wait refuses, so a provider that keeps naming new resets cannot hold a launch; a model limit after the
wait steps down as usual. Nothing is written during the wait: no branch, checkpoint or ledger row exists yet. The wait
applies only where the step-down applies, so the unchanged cases below never wait.

These cases refuse, without a step-down and without a wait, and print the `Quota exhausted:` line, which names the reset
and the resume time or says that no reset time was named:

- an account limit that names no reset (for example "credit balance is too low"), or whose reset lies beyond the window;
- an account limit that is still in force after the one wait;
- an active provider-wide cooldown whose stored answer is not an account limit with a reset inside the window;
- `--no-fallback`;
- a runner without a ladder;
- a model that is not on its runner's ladder;
- the last rung, or every lower rung in cooldown.

`--skip-preflight`, `HOLON_SKIP_PREFLIGHT=1` and dry runs do not consult the pre-flight, so the launch keeps its model
and the first stage that hits the quota steps down instead.

### Return to the higher model

A flow that stepped down keeps its model until it ends, including across resumes that do not name a model. A launch or a
resume that names `claude-fable-5-2` (or `fable`) after its recorded cooldown has expired probes it and runs on it; the
expired cooldown file is removed when it is read. A flow never climbs back by itself. The default model of a launch that
names none is unchanged (`claude-opus-5-5` for the claude runner).

## Salvage, resume and the ACT-BUDGET record

1. After a breached turn, whatever the agent already wrote to its artefact is kept on disk (salvage).
2. Exactly one resume turn is attempted, but only when the salvaged artefact is incomplete (not usable, or missing a
   required section) and the stage still has time left: a breach that left a complete artefact needs none. Its prompt
   repeats the task context, states that the file is partial, and lists only the missing sections. It is bounded by both
   the turn budget and what is left of the stage budget; if the stage has no time left, no resume is attempted.
3. If the artefact is usable after the resume (it exists, exceeds the size floor and its metrics table parses), the plan
   stage carries on normally and nothing is recorded. The executor is different: its resume may only touch the execution
   notes, so it can never finish code that was cut off. Any breach of the executor's implementation turn is therefore a
   failure, even when the notes are usable, and continues with step 4. A breach confined to the executor's notes-only
   re-prompt after a clean implementation turn is only logged: the code is complete and is committed.
4. Otherwise one action record is appended to `holon-knowledge/ledger/executions.jsonl` through `append_action_record()`
   (which takes `LedgerLock`), and the entrypoint exits non-zero. No other ledger file is written and no new ledger is
   created.

The record has these fields in addition to the standard action fields (see [Ledger Schema](ledger_schema.md)):

| Field             | Value                                                                   |
| ----------------- | ----------------------------------------------------------------------- |
| `entry_type`      | `action`                                                                |
| `action_id`       | `ACT-BUDGET-{epoch}-{8 hex}`                                            |
| `execution_id`    | The plan id (planner) or execution id (executor) the failure belongs to |
| `event_type`      | `budget_breach`                                                         |
| `category`        | `budget`                                                                |
| `outcome`         | `failure`                                                               |
| `stage`           | `plan` or `execute`                                                     |
| `budget_name`     | The budget that fired last: `turn`, `stall` or `stage`                  |
| `budget_seconds`  | That budget's limit in seconds                                          |
| `elapsed_seconds` | Seconds elapsed against that budget when it fired                       |
| `error_context`   | Human-readable description, including the stage's total elapsed time    |
| `target`          | The artefact path (`plans/I-.../P-*.md` or `executions/E-*.md`)         |

The record is written in one place only, once per stage failure. The planner commits it together with the salvaged
partial plan on the plan branch (no `plans.jsonl` entry is made for an unusable plan). The executor first commits the
agent's working-tree changes in `execute: E-... partial work (failed) for plan ...`, then commits the record with the
failed execution summary (`status: failure`) and the partial notes in `execute: E-... failed for plan ...` rather than
`completed`. Gitignored files are never committed, and the agent's own commits are never squashed, amended or rewritten
(see [Partial work on failure](#partial-work-on-failure)).

Host-side stage ceilings in `holon flow` (below) never write an ACT-BUDGET record, so a failure is not recorded twice.

### Partial work on failure

An execution's code is never silently dropped. The executor configures its repo-local git identity straight after it
creates the execution branch, so commits the agent makes step by step land on that branch. On every non-success status
that reaches the commit step (a budget breach, an agent exit other than 0, an empty diff or any other failure), the
executor stages everything except `holon-knowledge/ledger/executions.jsonl`, the run's own notes file, and proxy sidecar
scratch files (wire logs, cache directories and cache SQLite databases, which are also excluded and logged on both
host-side interrupted-run salvage and executor completion commits): tracked modifications and deletions, and untracked
files that `.gitignore` does not exclude. It commits them in `execute: E-... partial work (failed) for plan ...`, ahead
of the failure commit for the notes and the ledger row. The pre-push safety and sync checks apply unchanged, and the
successful path still makes one `completed` commit.

The failure summary row in `executions.jsonl` keeps its failure status, `status: failure` for a budget breach, an agent
exit other than 0 or any other failure, and `status: failed` for an empty or unverified diff, and gains an optional
`partial_head` field: the sha of the salvaged commit, or of the agent's own last commit when the tree was already clean.
It is absent when nothing differs from the plan tip, and always absent on success. A superseding sync or recovery row
repeats it. The salvaged commit is pushed even when the failure commit has nothing to stage, for example when the ledger
append failed.

When the push of the execution branch is refused, the executor prints the branch, the local head sha and git's reason on
stderr. It then prints `git format-patch --stdout <plan tip>..HEAD` between the `BEGIN UNPUSHED EXECUTION PATCH` and
`END UNPUSHED EXECUTION PATCH` lines, and exits non-zero. Every line is redacted. Env files, credential stores and
secrets directories (`UNPUSHED_PATCH_EXCLUDED_GLOBS`: `.env`, `.env.*`, any name containing `credential`, `.netrc`,
`.npmrc`, `.pypirc`, `.pgpass`, private-key and keystore files (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`,
`id_dsa*`, `id_ecdsa*`, `id_ed25519*`, PuTTY `*.ppk`, and PGP `*.asc` and `*.gpg`) and anything under a `secrets/`
directory, at any depth and in any case) are left out of the patch and the diffstat, and a line before the block names
the ones that changed. A PEM, OpenSSH or armoured PGP private-key block, or the private lines of a PuTTY key, in any
other file has its key material masked line by line before the patch is redacted, keeping its marker lines. Masking
stops at the end marker, at the first line that is not key material, and at every patch header, so a file that only
names a marker leaves the rest of the patch intact. The block is capped at `UNPUSHED_PATCH_MAX_BYTES` (96 KiB), which is
below the redaction input limit, and the raw patch is measured before it is redacted. Above the cap,
`git diff --stat <plan tip>..HEAD` is printed with a line saying the patch was omitted. A pre-push sync merge with
`main` adds `main`'s commits to that range, so a large merge can push the patch past the cap. To recover the work, copy
the lines between the markers from the captured container log into a file, then run `git am <file>` on a checkout of the
plan branch. Files left out by name, and masked key material, cannot be recovered from the printed patch: masked added
lines apply as the literal `[REDACTED PRIVATE KEY]` text, so re-create those files from their source. A hunk whose
context or removed lines were masked no longer matches, and needs `git am --reject` or a manual edit.

A `holon flow --checkpoint` or `holon flow --from-stage execute` resume at Stage 3 looks for the newest failed execution
branch under the plan whose latest summary row has either failure status (`failure` or `failed`) and carries a
`partial_head`, and passes it to the executor as a fourth argument. The executor fetches that branch and re-reads
`partial_head` from its own ledger. When the partial head descends from the plan tip, the new execution branch is cut
from it, and the agent's prompt gets a note saying it continues that partial work. The empty-diff guard still compares
against the plan tip. Otherwise, the executor starts from the plan tip and logs why. A plain
`holon execute <plan_branch>` and a flow that is not resumed at Stage 3 always start from the plan tip.

## Stage summary lines

Every stage reports elapsed time against its budget in the form `stage: status (elapsed min / budget min)`, for example
`plan: ok (4.1 min / 35 min)`. Elapsed minutes carry one decimal; whole-minute budgets are printed as integers. An
unlimited stage prints `unlimited` in place of the budget, for example `execute: ok (73.2 min / unlimited)`.

- The planner and executor entrypoints print the line when they finish (`plan: ok ...`, `execute: failed ...`).
- `holon flow` logs it for every stage and prints it in the flow summary. The review stage's budget is one review
  iteration budget per iteration it ran; each iteration also logs `iteration N review: ok (... / 120 min)`. Within an
  iteration, pending GitHub CI checks are re-probed every `CI_REGISTRATION_POLL_SECONDS` (15 s) for at most the rest of
  that iteration's `review_iteration` budget; checks still pending at that deadline count as a CI finding, never a pass.
- A `holon flow` intent, plan or execute stage that returns after its ceiling is marked failed with an error naming the
  budget, which stops the pipeline. All reviewer agent turns of one iteration share that iteration's `review_iteration`
  budget (one stage timer per ensemble), and a reviewer whose turn breaches it is `FAILED`. A review iteration that
  overruns stops the review loop without consensus (an iteration that reaches consensus is kept). Any iteration that is
  not approved stops the loop as well, because no automatic resolver runs, so the review stage runs at most one
  iteration. The review and calibration stages are never downgraded after the fact: a review that reached consensus has
  already posted its approval and must still be calibrated before the merge, and calibration is the last stage. Their
  overrun is logged as a `WARNING` and recorded as `budget_overrun` in the stage payload. Both review checks use the
  same source, so `HOLON_STAGE_BUDGET_SECONDS` replaces the per-iteration budget in the loop and in the stage ceiling
  (that value times the iterations run).

The flow execute stage runs no host-side test suite: the executor container runs and records its own tests within the
handed-down ceiling, and writes the stage's `elapsed_seconds` and `budget_seconds` on its execution summary row (see
[Ledger Schema](ledger_schema.md)). A superseding empty-diff row written by the flow repeats those fields.

## Entropy budget

The entropy budget is the blast-radius limit a plan must respect (see [Safety](safety.md)). It is not a wall-clock
budget, but it lives in the same module so that there is exactly one source of truth for it.

- **One shared default.** `budgets.DEFAULT_ENTROPY_BUDGET` (`15.0`) is used by both the planner and the executor; there
  are no other entropy-budget literals.
- **One resolver.** `budgets.resolve_entropy_budget(plan_row, intent_row)` returns a finite, non-negative
  `entropy_budget` from the plan's `plans.jsonl` row, else from the intent's `intents.jsonl` row, else the shared
  default. Missing, `null`, non-numeric, NaN, infinite or negative values fall through to the next source.
- **Persisted once.** The planner resolves the budget from the intent, shows it to the planning agent
  (`{budget_from_intent}` in the planner template) and writes the same value as `entropy_budget` on the plan row. The
  executor and the flow read it back through the resolver, so historic plan rows without the field fall back to the
  intent's budget.
- **Bounded re-planning.** A plan above its budget that lists no sub-intent list is sent back to Stage 2 at most
  `budgets.MAX_REPLAN_ATTEMPTS` (`2`) times, with a short re-plan request passed to the planner container through
  `HOLON_REPLAN_FEEDBACK` (never written to a ledger). After that, Stage 3 fails with a message naming the entropy, the
  budget and the number of attempts. Under `holon flow`, when the plan row can be read before dispatch, an over-budget
  plan is refused before the executor container starts: that attempt creates no execution branch and appends no
  `executions.jsonl` row. Each rejected plan keeps its `plans.jsonl` row on its plan branch, and those refusals, the
  re-plan count and the final failure are recorded only in the flow's stage results, log and checkpoint
  (`.holon/flow/checkpoint-<slug>.json`; a sub-intent's is keyed on its intent branch instead). When the plan row cannot
  be read before dispatch, the executor refuses the plan itself and the flow reads the `over_budget` row it records on
  an execution branch. The executor's `over_budget` summary row is written only when the executor itself refuses the
  plan, as in that case or a direct `holon execute` run, which then exits with code 3 (`OVER_BUDGET_EXIT_CODE`) only
  when that row is committed and then either pushed or kept local because pushing is disabled, and with code 1 otherwise
  (see
  [Entropy Budget and Decomposition Evaluation](executor/execution_architecture_specification.md#5-entropy-budget-and-decomposition-evaluation)).
  For an intent already at `budgets.MAX_SUB_INTENT_DEPTH`, the re-plan request asks only for a smaller plan, since a
  sub-intent list would be refused there.
- **Bounded nesting.** Child intents created from a sub-intent list carry `sub_intent_depth`; the flow refuses to
  recurse beyond `budgets.MAX_SUB_INTENT_DEPTH` (`2`).
