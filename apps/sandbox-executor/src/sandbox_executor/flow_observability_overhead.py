from __future__ import annotations

import contextlib
import json
import math
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.flow_observability import (
    NOT_MEASURED,
    TURN_OBSERVABILITY_SCHEMA,
)

OUTSIDE_AGENT_BUCKETS: tuple[str, ...] = (
    "container_start",
    "git_sync_push",
    "ci_wait",
    "quota_wait",
    "slot_wait",
)
DEFAULT_OVERHEAD_LOG_RELPATH: Path = Path(".holon") / "observability" / "overhead.jsonl"
OVERHEAD_OBSERVABILITY_SCHEMA: dict[str, Any] = {
    "version": 1,
    "not_measured_sentinel": NOT_MEASURED,
    "fields": {
        "timestamp_utc": "ISO-8601 UTC timestamp",
        "stage": "Stage name",
        "bucket": list(OUTSIDE_AGENT_BUCKETS),
        "duration_seconds": "float|not_measured",
        "detail": "Optional detail string",
    },
}

_BUCKET_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("container_start", ("container", "docker", "sandbox_start", "sandbox_boot", "image_pull", "vm_start")),
    (
        "git_sync_push",
        (
            "git_sync",
            "git_push",
            "git_fetch",
            "git_pull",
            "git_rebase",
            "git_checkout",
            "worktree",
            "push_branch",
            "sync_branch",
        ),
    ),
    ("ci_wait", ("ci_wait", "ci_check", "ci_poll", "github_check", "checks_wait", "status_check", "pr_checks")),
    ("quota_wait", ("quota", "rate_limit", "ratelimit", "backoff", "cooldown", "throttle")),
    ("slot_wait", ("slot", "admission", "queue_wait", "concurrency_wait", "overlap_wait", "lease_wait")),
)


def _as_non_negative_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        return None
    return round(numeric, 6)


def classify_overhead_bucket(step_name: str) -> str | None:
    normalised = step_name.strip().lower()
    if not normalised:
        return None
    if normalised in OUTSIDE_AGENT_BUCKETS:
        return normalised
    for bucket, keywords in _BUCKET_KEYWORDS:
        if any(token in normalised for token in keywords):
            return bucket
    return None


def build_overhead_record(
    stage: str,
    bucket: str,
    duration_seconds: float | int | None,
    *,
    timestamp_utc: str | None = None,
    detail: str = "",
) -> dict[str, Any]:
    if bucket not in OUTSIDE_AGENT_BUCKETS:
        allowed = ", ".join(OUTSIDE_AGENT_BUCKETS)
        raise ValueError(f"Invalid overhead bucket {bucket!r}; expected one of: {allowed}")
    measured = _as_non_negative_float(duration_seconds)
    return {
        "timestamp_utc": datetime.now(UTC).isoformat() if timestamp_utc is None else timestamp_utc,
        "stage": stage.strip() or "turn",
        "bucket": bucket,
        "duration_seconds": measured if measured is not None else NOT_MEASURED,
        "detail": str(detail),
    }


def append_overhead_record(path: str | Path, record: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), separators=(",", ":")) + "\n")


# why: the log lives inside target repositories and must never show in their git status
def _ignore_observability_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    gitignore = directory / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*\n", encoding="utf-8")


def record_overhead_to_dir(
    worktree: str | os.PathLike[str] | None,
    stage: str,
    bucket: str,
    duration_seconds: float,
    *,
    detail: str = "",
) -> None:
    if not worktree or not os.path.isdir(worktree):
        return
    log_path = Path(worktree) / DEFAULT_OVERHEAD_LOG_RELPATH
    row = build_overhead_record(stage, bucket, duration_seconds, detail=detail)
    with contextlib.suppress(OSError):
        _ignore_observability_dir(log_path.parent)
        append_overhead_record(log_path, row)


def record_overhead_timing(
    context: object, stage: str, bucket: str, duration_seconds: float, *, detail: str = ""
) -> None:
    worktree = getattr(context, "target_worktree", None)
    record_overhead_to_dir(worktree, stage, bucket, duration_seconds, detail=detail)


def read_overhead_rows(path: str | Path) -> list[dict[str, Any]]:
    target = Path(path)
    if not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("{"):
            with contextlib.suppress(json.JSONDecodeError):
                obj = json.loads(stripped)
                if isinstance(obj, dict):
                    rows.append(obj)
    return rows


def _summarise_stage_overhead(stage_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    samples: dict[str, list[float]] = {bucket: [] for bucket in OUTSIDE_AGENT_BUCKETS}
    for row in stage_rows:
        bucket = str(row["bucket"])
        if (dur := _as_non_negative_float(row.get("duration_seconds"))) is not None:
            samples[bucket].append(dur)
    measured_totals = {b: round(sum(vs), 6) for b, vs in samples.items() if vs}
    total: float | str = round(sum(measured_totals.values()), 6) if measured_totals else NOT_MEASURED
    buckets: dict[str, dict[str, Any]] = {
        b: {"seconds": NOT_MEASURED, "percent": NOT_MEASURED} for b in OUTSIDE_AGENT_BUCKETS
    }
    for bucket, secs in measured_totals.items():
        pct: float | str = round(secs / total * 100.0, 2) if isinstance(total, float) and total > 0 else NOT_MEASURED
        buckets[bucket] = {"seconds": secs, "percent": pct}
    largest = max(measured_totals, key=lambda key: measured_totals[key]) if measured_totals else NOT_MEASURED
    return {
        "outside_agent_seconds": total,
        "buckets": buckets,
        "largest_overhead_bucket": largest,
    }


def summarise_overhead_by_stage(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if row.get("bucket") in OUTSIDE_AGENT_BUCKETS:
            grouped.setdefault(str(row.get("stage") or "turn"), []).append(row)
    return {stage: _summarise_stage_overhead(stage_rows) for stage, stage_rows in grouped.items()}


def merge_overhead_into_summary(
    summary: Mapping[str, Any],
    overhead_rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    summarised = summarise_overhead_by_stage(overhead_rows)
    merged = dict(summary)
    raw_stages = summary.get("stages")
    stages: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_stages.items() if isinstance(v, Mapping)}
        if isinstance(raw_stages, Mapping)
        else {}
    )
    merged["stages"] = stages
    if not summarised:
        return merged
    for stage, overhead_entry in summarised.items():
        if stage in stages:
            stages[stage]["outside_agent"] = overhead_entry
        else:
            stages[stage] = {
                "turns": 0,
                "wall_seconds": 0.0,
                "tokens_in": NOT_MEASURED,
                "tokens_out": NOT_MEASURED,
                "buckets": {},
                "largest_bucket": NOT_MEASURED,
                "tokens_by_model": {},
                "outside_agent": overhead_entry,
            }
    return merged


def combined_observability_schema() -> dict[str, Any]:
    return {
        **TURN_OBSERVABILITY_SCHEMA,
        "outside_agent_buckets": list(OUTSIDE_AGENT_BUCKETS),
        "overhead_schema": OVERHEAD_OBSERVABILITY_SCHEMA,
    }
