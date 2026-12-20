from __future__ import annotations

import argparse
import json
from typing import Any, cast

from sandbox_executor.flow_observability import (
    DEFAULT_LOG_RELPATH,
    NOT_MEASURED,
    TURN_OBSERVABILITY_SCHEMA,
    read_observability_rows,
    summarise_flow_observability,
)

ORDER = 73
_HELP = (
    "Summarize per-turn flow timing by stage (seconds, percentages, largest bucket) and model->edit->test cycles "
    "(zero LLM tokens)."
)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("flow-timing", help=_HELP, description=_HELP)
    parser.add_argument(
        "--log",
        default=None,
        help=f"Path to the turn observability log (JSON lines; defaults to {DEFAULT_LOG_RELPATH}).",
    )
    parser.add_argument("--json", action="store_true", help="Print the summary payload as JSON.")
    parser.add_argument("--schema", action="store_true", help="Print the turn observability schema as JSON and exit.")
    parser.set_defaults(_run=run)


def _format_seconds(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{round(float(value), 3)}s"
    return str(value)


def _format_bucket(name: str, entry: dict[str, Any]) -> str:
    secs, pct = entry.get("seconds", NOT_MEASURED), entry.get("percent", NOT_MEASURED)
    if isinstance(secs, (int, float)) and not isinstance(secs, bool):
        pct_text = (
            f"{round(float(pct), 2)}%" if isinstance(pct, (int, float)) and not isinstance(pct, bool) else str(pct)
        )
        return f"{name} {round(float(secs), 3)}s ({pct_text})"
    return f"{name} {NOT_MEASURED}"


def _stage_lines(stage: str, totals: dict[str, Any]) -> list[str]:
    header = (
        f"stage {stage}: turns {totals['turns']}, wall {_format_seconds(totals['wall_seconds'])}, "
        f"tokens in {totals['tokens_in']} out {totals['tokens_out']}, largest bucket {totals['largest_bucket']}"
    )
    buckets = cast("dict[str, dict[str, Any]]", totals["buckets"])
    bucket_text = ", ".join(_format_bucket(name, entry) for name, entry in buckets.items())
    return [header, f"  buckets: {bucket_text}"]


def _text_lines(payload: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    stages = cast("dict[str, dict[str, Any]]", payload["stages"])
    if not stages:
        lines.append("stages: none")
    for stage, totals in stages.items():
        lines.extend(_stage_lines(stage, totals))
    cycles = cast("dict[str, Any]", payload["cycles"])
    lines.append(
        f"cycles: count {cycles['cycle_count']}, median {_format_seconds(cycles['median_cycle_seconds'])}, "
        f"time to first green {_format_seconds(cycles['time_to_first_green_seconds'])}"
    )
    return lines


def run(args: argparse.Namespace) -> int:
    if args.schema:
        print(json.dumps(TURN_OBSERVABILITY_SCHEMA, indent=2))
        return 0
    log_path = args.log if args.log is not None else str(DEFAULT_LOG_RELPATH)
    payload = summarise_flow_observability(read_observability_rows(log_path))
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("\n".join(_text_lines(payload)))
    return 0
