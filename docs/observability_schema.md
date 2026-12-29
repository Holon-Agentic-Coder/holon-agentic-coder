# Flow Observability Row Schemas

Holon records flow timing data in two append-only JSON Lines (JSONL) files under `.holon/observability/`:

- `.holon/observability/turns.jsonl` — per-turn in-agent timing, token usage, tool calls, edits, and test runs.
- `.holon/observability/overhead.jsonl` — per-stage outside-agent overhead timing split into five allow-listed buckets.

Both files use schema version `1` and share the `"not_measured"` sentinel policy for unmeasured values.

## `turns.jsonl` Schema (Version 1)

Defined by `TURN_OBSERVABILITY_SCHEMA` in `sandbox_executor.flow_observability` (printable via
`holon flow-timing --schema`).

| Field                | Type / Allowed Values      | Description                            |
| -------------------- | -------------------------- | -------------------------------------- |
| `timestamp_utc`      | `string` (ISO-8601 UTC)    | UTC timestamp when the turn started.   |
| `stage`              | `string`                   | Flow stage name (e.g. `plan`, `exec`). |
| `runner`             | `string \| "not_measured"` | Runner identifier or `"not_measured"`. |
| `model`              | `string \| "not_measured"` | Model identifier or `"not_measured"`.  |
| `model_wait_seconds` | `float \| "not_measured"`  | Measured model wait duration.          |
| `tokens_in`          | `int \| "not_measured"`    | Input tokens consumed in the turn.     |
| `tokens_out`         | `int \| "not_measured"`    | Output tokens generated in the turn.   |
| `tokens_cached_read` | `int \| "not_measured"`    | Cached input tokens read in the turn.  |
| `tokens_cache_write` | `int \| "not_measured"`    | Tokens written to the prompt cache.    |
| `tool_calls`         | `list[object]`             | Normalized tool invocations.           |
| `edits`              | `list[object]`             | File edit records extracted from turn. |
| `test_runs`          | `list[object]`             | Test command executions in the turn.   |
| `idle_seconds`       | `float \| "not_measured"`  | Residual in-turn idle time.            |
| `wall_seconds`       | `float`                    | Engine wall-clock seconds for turn.    |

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

## Ecosystem-Audit Consumption

The ecosystem audit can evaluate the agent-loop efficiency aspect with zero LLM tokens either by reading
`.holon/observability/turns.jsonl` and `.holon/observability/overhead.jsonl` directly against the v1 schemas above, or
by invoking `holon flow-timing --json`:

- **In-agent execution** is read from `stages.<stage>.buckets` (`model_wait`, `read`, `search`, `edit`, `shell`,
  `test_run`, `idle`) and `cycles` (`cycle_count`, `median_cycle_seconds`, `time_to_first_green_seconds`).
- **Outside-agent overhead** is read from `stages.<stage>.outside_agent` (`outside_agent_seconds`,
  `largest_overhead_bucket`, and the five buckets `container_start`, `git_sync_push`, `ci_wait`, `quota_wait`,
  `slot_wait`).
- Consumers must treat `"not_measured"` as absent rather than `0.0` when computing medians, ratios, or regressions.
