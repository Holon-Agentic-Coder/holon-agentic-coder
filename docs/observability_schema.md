# Flow Observability Row Schemas

Holon records flow timing data in two append-only JSON Lines (JSONL) files under `.holon/observability/`:

- `.holon/observability/turns.jsonl` — per-turn in-agent timing, token usage, tool calls, edits, and test runs.
- `.holon/observability/overhead.jsonl` — per-stage outside-agent overhead timing split into five allow-listed buckets.

Both files use schema version `1` and share the `"not_measured"` sentinel policy for unmeasured values.

## `turns.jsonl` Schema (Version 1)

Defined by `TURN_OBSERVABILITY_SCHEMA` in `sandbox_executor.flow_observability` (printable via
`holon flow-timing --schema`).

| Field                | Type / Allowed Values      | Description                                                                                                    |
| -------------------- | -------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `timestamp_utc`      | `string` (ISO-8601 UTC)    | UTC timestamp when the turn started.                                                                           |
| `stage`              | `string`                   | Flow stage (`plan`, `execute`, `review`, `calibrate`, `"turn"` for unclassified callers, or `"not_measured"`). |
| `turn_kind`          | `string \| "not_measured"` | Allow-listed kind of agent turn or `"not_measured"` for unclassified callers.                                  |
| `runner`             | `string \| "not_measured"` | Runner identifier or `"not_measured"`.                                                                         |
| `model`              | `string \| "not_measured"` | Model identifier or `"not_measured"`.                                                                          |
| `model_wait_seconds` | `float \| "not_measured"`  | Measured model wait duration.                                                                                  |
| `tokens_in`          | `int \| "not_measured"`    | Input tokens consumed in the turn.                                                                             |
| `tokens_out`         | `int \| "not_measured"`    | Output tokens generated in the turn.                                                                           |
| `tokens_cached_read` | `int \| "not_measured"`    | Cached input tokens read in the turn.                                                                          |
| `tokens_cache_write` | `int \| "not_measured"`    | Tokens written to the prompt cache.                                                                            |
| `tool_calls`         | `list[object]`             | Normalized tool invocations.                                                                                   |
| `edits`              | `list[object]`             | File edit records extracted from turn.                                                                         |
| `test_runs`          | `list[object]`             | Test command executions in the turn.                                                                           |
| `idle_seconds`       | `float \| "not_measured"`  | Residual in-turn idle time.                                                                                    |
| `wall_seconds`       | `float`                    | Engine wall-clock seconds for turn.                                                                            |

A row holds one more key, `tokens_by_model` (`optional_fields` in the schema), when the runner reports the usage of
several models for the turn, or of exactly one model that is not the `model` of the row. A row whose `model` is
`"not_measured"` holds the key for one reported model too. The key maps each reported model to its own `tokens_in`,
`tokens_out`, `tokens_cached_read` and `tokens_cache_write`, each `int | "not_measured"`. The four counts of the row
itself are then the counts of the whole turn. A row does not hold the key when the one reported model equals its
`model`, or when that one model has no count at all. Model names are compared as they are written, so a turn started
with an alias such as `opus` holds the key with the full name that the runner reports.

### Turn Kinds and Stage Values

Every row emitted by a holon flow turn records one of ten allow-listed `turn_kind` values (defined in
`sandbox_executor.turn_identity.TURN_KINDS`), or `"not_measured"` when an unclassified caller invokes `run_turn`
directly without setting a turn identity:

- `plan`: `planner`
- `execute`: `executor`, `executor_self_check_repair`, `executor_self_explaining_repair`, `executor_test_failure_fix`
- `review`: `reviewer`, `resolver_review_finding`, `resolver_test_failure`, `acceptance_checker`
- Any target-sync stage (`plan`, `execute`, `review`, `calibrate`, or `"not_measured"` when an older host omits `stage`
  from the conflict resolver role input): `resolver_merge_conflict`

Unclassified callers default `stage` to `"turn"` and `turn_kind` to `"not_measured"`. Schema version remains `1`;
`turn_kind` is additive and pre-`turn_kind` rows remain readable.

### Nested `turns.jsonl` Objects

- `tool_calls[]`:
  - `kind`: one of `read`, `search`, `edit`, `shell`, `test_run`
  - `duration_seconds`: `float | "not_measured"`
  - `command`: `string`
  - `files`: `list[string]`
- `edits[]`:
  - `path`: `string | "not_measured"`
  - `lines_changed`: `int | "not_measured"`
- `test_runs[]`:
  - `command`: `string`
  - `duration_seconds`: `float | "not_measured"`
  - `passed`: `bool | "not_measured"`
  - `scope`: one of `targeted`, `full_suite`

### Example `turns.jsonl` Row

```json
{
  "timestamp_utc": "2026-12-20T17:00:00+00:00",
  "stage": "execute",
  "turn_kind": "executor",
  "runner": "claude",
  "model": "claude-sonnet-4-6",
  "model_wait_seconds": 3.0,
  "tokens_in": 120,
  "tokens_out": 40,
  "tokens_cached_read": 11950,
  "tokens_cache_write": 10929,
  "tool_calls": [
    { "kind": "edit", "duration_seconds": 1.0, "command": "", "files": ["a.py"] },
    { "kind": "test_run", "duration_seconds": 2.0, "command": "uv run pytest tests/test_a.py", "files": [] }
  ],
  "edits": [{ "path": "a.py", "lines_changed": 5 }],
  "test_runs": [
    { "command": "uv run pytest tests/test_a.py", "duration_seconds": 2.0, "passed": true, "scope": "targeted" }
  ],
  "idle_seconds": 0.0,
  "wall_seconds": 6.0
}
```

## `overhead.jsonl` Schema (Version 1)

Defined by `OVERHEAD_OBSERVABILITY_SCHEMA` in `sandbox_executor.flow_observability_overhead` (printable via
`holon flow-timing --overhead-schema`).

| Field              | Type / Allowed Values                                                              | Description                                      |
| ------------------ | ---------------------------------------------------------------------------------- | ------------------------------------------------ |
| `timestamp_utc`    | `string` (ISO-8601 UTC)                                                            | UTC timestamp when the overhead step recorded.   |
| `stage`            | `string`                                                                           | Flow stage name (defaults to `"turn"` if blank). |
| `bucket`           | `"container_start" \| "git_sync_push" \| "ci_wait" \| "quota_wait" \| "slot_wait"` | Allow-listed outside-agent overhead bucket.      |
| `duration_seconds` | `float \| "not_measured"`                                                          | Non-negative duration rounded to 6 decimals.     |
| `detail`           | `string`                                                                           | Optional step detail string (empty by default).  |

### Example `overhead.jsonl` Row

```json
{
  "timestamp_utc": "2026-12-20T17:00:08+00:00",
  "stage": "execute",
  "bucket": "git_sync_push",
  "duration_seconds": 4.25,
  "detail": "push branch to origin"
}
```

## Outside-Agent Buckets

Time outside the agent loop is classified into five allow-listed buckets defined in `OUTSIDE_AGENT_BUCKETS`:

| Bucket            | What It Measures                                                                        |
| ----------------- | --------------------------------------------------------------------------------------- |
| `container_start` | Sandbox container, Docker, VM boot, and image pull startup time.                        |
| `git_sync_push`   | Git fetch, pull, rebase, checkout, worktree setup, branch sync, and remote push time.   |
| `ci_wait`         | Waiting or polling for CI checks, GitHub status checks, and PR check suites.            |
| `quota_wait`      | Waiting on model API quota, rate limits, cooldowns, throttle windows, or backoff sleep. |
| `slot_wait`       | Waiting for admission slots, concurrency leases, queue placement, or overlap locks.     |

`classify_overhead_bucket(step_name)` performs case-insensitive allow-list and substring matching against deterministic
keyword tuples for these five buckets. When a step name is empty or unrecognised, it returns `None` rather than guessing
or coercing into a fallback bucket.

## `not_measured` Sentinel Policy

Both `turns.jsonl` and `overhead.jsonl` use `"not_measured"` (`NOT_MEASURED`) whenever a value is absent or invalid:

- Missing, uninstrumented, negative, boolean, or non-finite (`NaN`, `inf`) durations are stored as `"not_measured"`.
- Missing values are never estimated, backfilled, or coerced to `0.0`.
- In per-stage summaries, any bucket without measured rows reports
  `{"seconds": "not_measured", "percent": "not_measured"}`.
- When a stage has overhead rows whose durations are all `"not_measured"`, both `outside_agent_seconds` and
  `largest_overhead_bucket` are `"not_measured"`.
- When measured durations sum to `0.0`, per-bucket `percent` is `"not_measured"` to avoid division by zero.

## CLI Usage (`holon flow-timing`)

`holon flow-timing` summarises both logs with zero LLM tokens:

```bash
# Summarise turns and an explicit overhead log as JSON
holon flow-timing --log .holon/observability/turns.jsonl --overhead-log .holon/observability/overhead.jsonl --json

# Omit --overhead-log to automatically read sibling overhead.jsonl next to --log
holon flow-timing --log .holon/observability/turns.jsonl --json

# Print the turns.jsonl schema (version 1, unchanged)
holon flow-timing --schema

# Print the overhead.jsonl schema (version 1)
holon flow-timing --overhead-schema
```

Backward compatibility:

- When `--overhead-log` is omitted, `holon flow-timing` looks for `Path(log_path).with_name("overhead.jsonl")`.
- If that file does not exist or has no valid overhead rows, `flow-timing --json` omits `outside_agent` keys and remains
  byte-identical to Slice 1 (`summarise_flow_observability(...)`).
- When valid overhead rows are present for a stage, `stages.<stage>.outside_agent` is attached with
  `outside_agent_seconds`, `largest_overhead_bucket`, and `buckets` (mapping each of the five buckets to `seconds` and
  `percent`). Text output appends a matching `  outside_agent: ...` line under that stage.

### Token Types per Stage and Model

Each stage entry of `holon flow-timing --json` holds the key `tokens_by_model`. It maps each model that the turn rows of
the stage give counts to (the models in the row's `tokens_by_model`, else the row's `model`) to `turns` and to one
figure per token type: `tokens_in`, `tokens_out`, `tokens_cached_read` and `tokens_cache_write`. `--json` prints the
keys of every object sorted, so the models come in order of name. The example shows these keys of one stage entry:

```json
{
  "stages": {
    "execute": {
      "turns": 3,
      "tokens_in": 5213,
      "tokens_out": 1031,
      "tokens_by_model": {
        "claude-opus-5-5": {
          "turns": 2,
          "tokens_in": 210,
          "tokens_out": 430,
          "tokens_cached_read": 6308,
          "tokens_cache_write": 81028
        },
        "gpt-5-codex": {
          "turns": 1,
          "tokens_in": 5003,
          "tokens_out": 601,
          "tokens_cached_read": 70001,
          "tokens_cache_write": 811
        }
      }
    }
  }
}
```

Text output prints one line per model, in order of first appearance, directly below the stage line and above the
`  buckets: ...` line:

```text
stage execute: turns 3, wall 3.0s, tokens in 5213 out 1031, largest bucket not_measured
  model claude-opus-5-5: turns 2, tokens_in 210, tokens_out 430, tokens_cached_read 6308, tokens_cache_write 81028
  model gpt-5-codex: turns 1, tokens_in 5003, tokens_out 601, tokens_cached_read 70001, tokens_cache_write 811
```

How the figures are made:

- **Completeness rule.** A figure is the sum over the turns of its group only when every turn of the group has a whole
  number for that token type. When one turn has no count, the figure is `"not_measured"`; the sum of the other turns is
  never shown. A reported `0` is a count and stays `0`.
- **Stage totals.** `stages.<stage>.tokens_in` and `stages.<stage>.tokens_out` follow the same rule over all turns of
  the stage. There is no stage total for the two cache types.
- **No figure adds two token types.** Each count is recorded as the runner reports it. Some runners count cached input
  inside the input count and others report it apart, so the four figures are shown side by side and never added up.
- **Turns that name no model.** Rows whose `model` is missing, empty or `"not_measured"` and that hold no
  `tokens_by_model` form one group under the key `not_measured`. It shows `turns`, and its four figures are all
  `"not_measured"`, because the turns may come from different models.
- **Several models or one other model in a turn.** When the row holds `tokens_by_model`, each model in it takes its own
  counts. The model named at the start of the turn gets no entry for that turn unless the runner reports it. The turn
  counts in `turns` of each of these models, so the `turns` of the models can add up to more than the `turns` of the
  stage. A count that one model lacks reads `"not_measured"` for that model only. A row without `tokens_by_model` gives
  its counts to the model that the row names.
- **Stage without a turn.** A stage that has overhead rows and no turn row has `"tokens_by_model": {}` and prints no
  model line.
- **Old logs.** A row written before `tokens_cached_read` and `tokens_cache_write` existed stays readable: a missing
  count is read as `"not_measured"`. Old rows, new rows and logs that mix both are summarised with and without
  `--overhead-log`. A row written without `tokens_by_model` keeps its counts under the model it names. The schema
  version stays `1`; the two row fields and the key `tokens_by_model` are additive.

## Ecosystem-Audit Consumption

The ecosystem audit can evaluate the agent-loop efficiency aspect with zero LLM tokens either by reading
`.holon/observability/turns.jsonl` and `.holon/observability/overhead.jsonl` directly against the v1 schemas above, or
by invoking `holon flow-timing --json`:

- **In-agent execution** is read from `stages.<stage>.buckets` (`model_wait`, `read`, `search`, `edit`, `shell`,
  `test_run`, `idle`) and `cycles` (`cycle_count`, `median_cycle_seconds`, `time_to_first_green_seconds`).
- **Token types** are read per stage and model from `stages.<stage>.tokens_by_model` (`turns`, `tokens_in`,
  `tokens_out`, `tokens_cached_read`, `tokens_cache_write`).
- **Outside-agent overhead** is read from `stages.<stage>.outside_agent` (`outside_agent_seconds`,
  `largest_overhead_bucket`, and the five buckets `container_start`, `git_sync_push`, `ci_wait`, `quota_wait`,
  `slot_wait`).
- Consumers must treat `"not_measured"` as absent rather than `0.0` when computing medians, ratios, or regressions.
