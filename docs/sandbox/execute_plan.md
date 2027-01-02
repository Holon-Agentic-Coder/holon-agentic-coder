# Running Execution via Docker

This guide explains how to run the Sandbox Executor role using the Docker sandbox environment.

The Executor checks out a plan branch, runs the AI coding agent to implement changes, executes validation test suites,
records execution results in the ledger `holon-knowledge/ledger/executions.jsonl`, and commits the execution branch,
which the host then pushes.

For in-depth specifications of the execution architecture and credentials mapping, refer to:

- [Sandbox Executor Architecture Specification](../executor/execution_architecture_specification.md)
- [Agent Credentials & API Key Requirements](../executor/agent_credentials_requirements.md)

---

## Recommended Execution Methods (Holon CLI)

> [!IMPORTANT] **Use the Holon CLI instead of raw `docker run` commands.** Always run sandbox executions via the Holon
> CLI, which handles setting up the container and environment, mapping directly into the
> [3-Tier Fallback Contract](../executor/agent_credentials_requirements.md#the-3-tier-fallback-contract).

You can run Sandbox Execution via any of the following standard pathways:

### Option A: Globally Installed Tool (`uv tool`)

If installed globally via `uv tool install ./apps/sandbox-executor` (from repository root) or
`uv tool install "git+https://github.com/Holon-Agentic-Coder/holon-agentic-coder.git@main#subdirectory=apps/sandbox-executor"`
(can pin `@main`, release `@<tag>`, or immutable `@<commit-sha>`):

```bash
holon execute "I-1782654790-bootstrap-holon-cli-intent/P-1784988130-ANA-G3.8FM/_" --agent antigravity-agent --model gemini-3.8-flash-medium
```

### Option B: Ephemeral Execution (`uvx`)

Run on-demand without prior installation:

> [!WARNING] **Always specify `--from` when invoking via `uvx`.** Do not execute bare `uvx holon`. The package name
> `holon` is registered on public PyPI by an unrelated third-party project; omitting `--from` introduces a dependency
> confusion and namespace collision risk where `uvx` will attempt to download and run the third-party PyPI package.
> Additionally, local path invocations (`uvx --from ./apps/sandbox-executor`) must be run from the repository root.

```bash
# Run from local repository clone (must be run from repository root)
uvx --from ./apps/sandbox-executor holon execute "I-1782654790-bootstrap-holon-cli-intent/P-1784988130-ANA-G3.8FM/_" --agent antigravity-agent --model gemini-3.8-flash-medium

# Or directly from remote Git repository (can pin @main, release @<tag>, or immutable @<commit-sha>)
uvx --from "git+https://github.com/Holon-Agentic-Coder/holon-agentic-coder.git@main#subdirectory=apps/sandbox-executor" holon execute "I-1782654790-bootstrap-holon-cli-intent/P-1784988130-ANA-G3.8FM/_" --agent antigravity-agent --model gemini-3.8-flash-medium
```

### Option C: Repository Convenience Script (`./holon`)

Run from the repository root using the [`./holon`](../../holon) host wrapper:

```bash
./holon execute "I-1782654790-bootstrap-holon-cli-intent/P-1784988130-ANA-G3.8FM/_" --agent antigravity-agent --model gemini-3.8-flash-medium
```

The Holon CLI automatically handles setting up the container and environment, mapping directly into the
[3-Tier Fallback Contract](../executor/agent_credentials_requirements.md#the-3-tier-fallback-contract):

### 1. Ephemeral Secret & Env Forwarding (Tier 1 & 2)

The script searches the host environment for active tokens and passes them down as Docker environment flags (`-e`):

- **GitHub Token Discovery**: Auto-detects tokens using `GITHUB_TOKEN` or `GH_TOKEN` environment variables, or
  automatically executes the host `gh auth token` command.
- **Agent Keys & Configuration**: Forwards all environment variables starting with `HOLON_AGENT_` (such as
  `HOLON_AGENT_KEY`, `HOLON_AGENT_OSS_MODE`, and `HOLON_AGENT_EFFORT`).

### 2. Session Directory Mounts (Tier 3)

The wrapper checks the host user's home folder for existing agent credentials/sessions and maps them into the container
under `/home/holon/...` as read-only (`:ro`) mounts:

- **`antigravity`**: Maps `~/.gemini/antigravity-cli` and `~/.config/antigravity`
- **`claude`**: Maps `~/.config/claude`
- **`codex`**: Maps `~/.codex`
- **`pi`**: Maps `~/.config/pi`

### 3. Host Worktree and Host-Side Git

The executor works in place on the flow's host-provisioned `flow-<slug>` worktree, bind-mounted at
`/home/holon/.holon-sandbox/workspace` with `HOLON_TARGET_WORKTREE` naming the same path. The container only commits.
The host, with its own git credentials, fetches the plan and target branches before the container starts and pushes
every new execution branch after it returns (including a failed one, so a resume can find it). No `ssh-agent` socket is
mounted and a worktree whose `origin` is an SSH URL works.

### 4. Optional Token Reduction Proxy (`--token-reduce`)

```bash
./holon execute "I-1782654790-bootstrap-holon-cli-intent/P-1784988130-ANA-G3.8FM/_" \
  --agent antigravity-agent --model gemini-3.8-flash-medium --token-reduce
```

`--token-reduce` routes the sandbox's HTTP(S) egress through a locally-owned holon-coherence proxy sidecar so agent
responses can be compacted before they are tokenized.

> [!WARNING] **`--token-reduce` is experimental.** The sidecar runs the holon-coherence proxy image and the mitmproxy
> addon that image ships: `holon-coherence:latest` when built locally with `holon-coherence build`, otherwise
> `ghcr.io/holon-agentic-coder/holon-coherence:latest`, pulled on first use (`HOLON_COHERENCE_IMAGE` pins another
> image). If the image cannot start or its proxy never answers, the CLI logs an actionable error and the run continues
> with **direct egress**: no interception takes place.

> [!WARNING] `--token-reduce` performs **local TLS interception**. A Holon Root CA is generated at
> `~/.holon/certs/holon-root-ca.crt` (with `basicConstraints=critical,CA:TRUE` and
> `keyUsage=critical,keyCertSign,cRLSign`, and rotated automatically once it would expire within 30 days).
>
> **Trust mechanism (merged bundle, not `update-ca-certificates`)**: the sandbox image runs as the unprivileged `holon`
> user, so the Debian trust store can never be refreshed. Instead the entrypoint concatenates the image's system store
> (`/etc/ssl/certs/ca-certificates.crt`) with the Holon CA into `/home/holon/.holon-ca-bundle.crt`, and `SSL_CERT_FILE`
> / `REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE` point at that merged file — those variables _replace_ the trust store, so
> pointing them at the single-cert Holon mount would break every legitimate HTTPS endpoint. `NODE_EXTRA_CA_CERTS` points
> at the Holon CA alone because it _augments_ Node's built-in roots.
>
> **Key exposure**: a MITM proxy inherently requires the CA **private key** to sign forged leaves, so
> `~/.holon/proxy-ca/mitmproxy-ca.pem` (key + cert, mode `0600`) and `mitmproxy-ca-cert.pem` are mounted **read-only
> into the proxy sidecar only** (`/home/mitmproxy/.mitmproxy`). The private key is never mounted into the _agent_
> container, which only ever receives the public certificate.
>
> **Retention / redaction posture**: the proxy cache (`~/.holon/proxy-cache`) is mounted read-only into the sidecar and
> sidecar logs are size-bounded, but **no credential redaction is implemented yet** (Phase 2). `--token-reduce` must
> therefore only be used against a locally-owned proxy.

- **Prerequisites**: the `docker` and `openssl` host binaries. If either is missing, the addon script is absent, the
  sidecar fails to start, or it never becomes ready, the CLI logs an actionable error and the run continues with
  **direct egress** — a dead proxy is never injected into the sandbox.
- **Isolation**: the sidecar runs on a per-run Docker network (`holon-net-<pid>-<uuid>`), is capped at
  `--memory=256m --cpus=0.5` with bounded log rotation, and both it and its network are removed when the run finishes
  (on every exit path, including early failures while assembling the `docker run` command).

### Environment contract

| Variable             | Effect                                                                                                                                                    |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `HOLON_TOKEN_REDUCE` | Opt-in without the flag (`1`, `true`, `yes`, `on`). Attaches to an already-running proxy; never starts one.                                               |
| `HOLON_PROXY_URL`    | Proxy URL used in the `HOLON_TOKEN_REDUCE` path. Defaults to the host gateway (`host.docker.internal:8080` on macOS/Windows, `172.17.0.1:8080` on Linux). |

> [!IMPORTANT] Host `HTTP_PROXY` / `HTTPS_PROXY` are **never** interpreted as opt-in. Sandbox networking is only changed
> when you pass `--token-reduce` or set `HOLON_TOKEN_REDUCE` explicitly.

---

## Incremental Execution Notes

The executor agent keeps its own notes incrementally instead of reporting everything in a final message:

- **Write protocol.** `holon-config/prompts/executor.template.md` (rendered by the executor when present) and the
  closing prompt instruction require the agent to create `executions/{execution_id}.md` before changing code, starting
  with a `# Execution Record:` title, a `## Summary` section and an `## Actual Metrics` table (`success_actual`,
  `entropy_actual`, `impact_actual`, `cost_actual`, `learning_value_actual`), then append to `## Steps Executed` as each
  step completes and finish with `## Tests Run`.
- **Validation.** Notes are _usable_ when they are at least 400 bytes and the metric rows of the `## Actual Metrics`
  section are numeric (read with the same section-scoped parser as plans, so an earlier table cannot stand in), and
  _complete_ when every section above is present. When they exist but are incomplete and the execute stage still has
  time left, exactly one follow-up turn asks the agent to append only the missing sections and explicitly not to modify
  code.
- **Acceptance Criteria Proof.** When an intent carries acceptance criteria that require proof, `build_execution_prompt`
  appends an `## Acceptance Criteria Proof` request to both template-rendered (including older templates) and built-in
  prompts. The agent records one entry per criterion in `executions/{execution_id}.md` with `Criterion:`, `Tests:`
  (`path/to/test_file.py::test_name`), `Entry point:`, and an optional `Unchanged quote:` when existing behaviour stays
  unchanged. After `run_self_check` and before `seams.measure_run_tests` (on `success` runs only),
  `WorkChecker.check_work` runs the named tests deterministically in at most one pytest process on the execution branch
  and one on the target-branch merge-base snapshot with branch-changed test files overlaid. Any missing, refused, or
  target-branch-passing criterion goes into at most one shared advisory repair turn (`run_agent_turn`), followed by one
  re-check. Unproven and not-measured criteria are reported in the flow log and optional summary-row fields without ever
  changing `status`, `failure_reason`, or `summary`. Criteria asking only for green CI or only for no
  docstrings/comments are exempt; split-part intents prove only their own delivered criteria; intents without criteria
  and codemod executions are not checked.
- **Truncation tolerance.** When the notes are complete and the runner reported a structured `"stopReason": "length"`
  for its final message, the non-zero exit code is treated as informational and the execution counts as successful. A
  bare exit code of 1 (the agent CLIs' generic error exit) is a failure. Success is judged from the implementation turn;
  a notes-only follow-up turn never turns a failed implementation turn into a success.
- **Report-only.** Validation never discards code changes: the summary row in `executions.jsonl` records
  `execution_notes`, `execution_notes_valid`, `elapsed_seconds` and `budget_seconds` (repeated, with every other field
  of the first row, in any `ledger_revision: 2` failure row that supersedes it), and incomplete notes are logged as a
  `WARNING`. When the agent wrote no notes, the summary row records `execution_notes_valid: false` and only the size of
  the implementation turn's output (`agent_output_bytes`, `agent_output_truncated`), not its text; a `WARNING` says so.
  The executor itself never writes an `executions/` file (the ledger summary remains the authoritative execution
  record). Output size, exit code and error context always describe the implementation turn, not a follow-up.
- **Budgets.** Executor turns run under the turn, stall and execute-stage budgets. Any breach of the implementation turn
  records one `ACT-BUDGET` action, marks the execution failed, stages the partial notes (but not the code changes) and
  exits non-zero, even when a notes-only resume made the notes usable. A breach confined to the notes-only re-prompt
  after a clean implementation turn does not fail the execution: the code is kept, the breach is logged as a `WARNING`
  and no `ACT-BUDGET` action is written. See [Turn and Stage Budgets](../budgets.md).

The executor prints `execute: ok (elapsed min / 45 min)` (or `failed`) when it finishes.

---

## Command Breakdown

- **`plan_branch`** (positional, required): The target plan branch to execute.
- **`--agent`** (optional): Agent runner to execute. Default: `HOLON_AGENT`, then the detected harness agent, then
  `antigravity-agent` (see [Runner and model resolution](../agents.md#runner-and-model-resolution)).
- **`--model`** (optional): Target LLM model name. Default: `HOLON_MODEL`, then the runner's default model
  (`gemini-3.8-flash-medium` for `antigravity-agent`).
- **`--skip-preflight`** (optional, flag): Skip the readiness probe that runs before the container starts (see
  [`holon doctor`](../executor/agent_credentials_requirements.md#readiness-probe-holon-doctor)).
- **`--token-reduce`** (optional, flag): **experimental / not yet functional** — route sandbox egress through the local
  token-reduction proxy (requires `docker` + `openssl`; performs local TLS interception, see
  [Optional Token Reduction Proxy](#4-optional-token-reduction-proxy---token-reduce)).

---

## Test Measurement

After the agent exits and the empty-diff guard passes, and before anything is staged, the executor runs
`uv run task test` in the worktree (`entrypoint/test_measurement.py`) and merges the result into its summary row:
`test_pass_rate` (`passed / (passed + failed + errored)` from the pytest summary line), `tests_passed`, `tests_failed`,
`tests_errored`, `test_exit_code`, `test_source: "stage_3"` and, when the tests could not run, `test_run_error`. A
missing `uv`, a timeout (`HOLON_TEST_MEASUREMENT_TIMEOUT_SECONDS`; the process group is killed), a missing pytest
summary or an empty run records `test_pass_rate: null` and a `test_run_error`, never a pass. Captured output is redacted
and capped. Runs that are not a successful execution (decomposed, over budget, failed, empty diff) are not measured. If
the test run changes tracked or untracked files, the executor logs a warning naming them.

Without a valid override the timeout is a 900 second floor scaled to the reference full-suite duration in
`entrypoint/suite_budget.py`: `max(900, ceil(1301 * 1.25 / 60) * 60)`, which is 1680 seconds today. The first full run
also records `test_duration_seconds`, `test_timeout_seconds`, `test_duration_fraction_of_timeout` and
`test_duration_over_budget` and, when the container's cgroup v2 `memory.peak` and `memory.max` are readable,
`test_peak_memory_fraction` and `test_peak_memory_over_budget`. The executor prints a warning when the run takes more
than 80% of the timeout or peaks above 85% of the container memory limit. Role containers size the pytest-xdist worker
count (`PYTEST_XDIST_AUTO_NUM_WORKERS`) to `HOLON_CONTAINER_MEMORY_LIMIT` when `HOLON_CONTAINER_XDIST_WORKERS` is unset
(`launcher/memory_sizing.py`): 3 workers at the default `3584m`, never more than 4 and never fewer than 1.

## Empty-Diff Guard

After the agent exits, the executor compares the working tree with the plan branch tip. If nothing changed outside
`holon-knowledge/ledger/`, `plans/` and `executions/`, the run is recorded in `executions.jsonl` as `status: "failed"`
with `failure_reason: "empty_diff"` (never `success`, never `test_pass_rate`), and only that ledger row is committed and
pushed. If the comparison itself fails, the run is recorded as failed with `failure_reason: "diff_unverified"`. The same
guard stops `holon flow` before Stage 4 and stops `holon review-loop` from creating or updating a PR for an empty
execution branch. `holon review-loop` fetches the execution and plan branches first and judges their origin copies,
which are what the PR is opened from; a fetch failure (for example a branch that was never pushed) skips the PR as
`diff_unverified` and the loop halts without consensus, and only a repository without an `origin` remote compares its
local branches.

When the diff is not empty, Stage 4 hands the same base-to-head diff (still without those metadata paths) to the
sandboxed reviewer ensemble: every reviewer must approve with zero findings, with a mergeable PR and green CI, and
findings stop the stage with exit 1 and no automatic resolver.

`holon flow` dispatches this same executor container for Stage 3 (via `dispatch_role_agent`), so the guard and the
ledger rows are identical whichever way the execution is launched.

---

## Related Documents

- [Executor Architecture Specification](../executor/execution_architecture_specification.md)
- [Agent Credentials & API Key Requirements](../executor/agent_credentials_requirements.md)
- [Planning Architecture Specification](../planner/planning_architecture_specification.md)
- [Creating a Plan in Sandbox](create_plan.md)
- [Turn and Stage Budgets](../budgets.md)
