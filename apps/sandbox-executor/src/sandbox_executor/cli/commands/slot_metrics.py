from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from typing import Any, cast

from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSE_DESCRIPTIONS, SKIP_CAUSE_ORDER
from sandbox_executor.orchestration.stage_metrics import (
    ALLOWED_GAP_FIELD,
    DEFAULT_ALLOWED_SILENCE_SECONDS,
    ORCHESTRATOR_GAP_SCHEMA,
    SLOT_DISABLED_SCHEMA,
    SLOT_IDLE_SCHEMA,
    SLOT_MISSING_SCHEMA,
    SLOT_RUNNING_SCHEMA,
    STAGE_ATTEMPT_SCHEMA,
    StageMetricsLog,
)

ORDER = 72
_NOW_CLOCK: Callable[[], float] = time.time
_MISSING_LOG_MESSAGE = "slot-metrics: --log is required"
_HELP = (
    "Summarize the per-stage metrics log per slot, per agent and model and per card, and the idle time of every "
    "slot per cause, for a time window (zero LLM tokens)."
)
_SCHEMA: dict[str, object] = {
    **STAGE_ATTEMPT_SCHEMA,
    "slot_idle_row": SLOT_IDLE_SCHEMA,
    "slot_running_row": SLOT_RUNNING_SCHEMA,
    "slot_missing_row": SLOT_MISSING_SCHEMA,
    "slot_disabled_row": SLOT_DISABLED_SCHEMA,
    "orchestrator_gap_row": ORCHESTRATOR_GAP_SCHEMA,
    ALLOWED_GAP_FIELD: "optional float seconds, orchestrator silence threshold recorded on slot-time rows",
    "default_allowed_silence_seconds": DEFAULT_ALLOWED_SILENCE_SECONDS,
    "idle_causes": IDLE_CAUSE_DESCRIPTIONS,
    "skip_cause_order": list(SKIP_CAUSE_ORDER),
}


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("slot-metrics", help=_HELP, description=_HELP)
    parser.add_argument("--log", default=None, help="Path to the stage metrics log (JSON lines).")
    parser.add_argument(
        "--since",
        type=float,
        default=None,
        help="Only attempts started at or after this epoch second; an idle interval counts from this second on.",
    )
    parser.add_argument(
        "--until",
        type=float,
        default=None,
        help="Only attempts ended at or before this epoch second; an idle interval counts up to this second.",
    )
    parser.add_argument("--json", action="store_true", help="Print the summary payload as JSON.")
    parser.add_argument(
        "--schema",
        action="store_true",
        help=(
            "Print the stage-attempt row schema, the slot idle and orchestrator gap row schemas and the documented "
            "idle causes as JSON and exit."
        ),
    )
    parser.set_defaults(_run=run)


def _group_lines(label: str, groups: dict[str, dict[str, object]]) -> list[str]:
    return [
        f"{label} {name}: attempts {totals['attempts']}, seconds {round(cast('float', totals['seconds']), 3)}, "
        f"tokens in {totals['tokens_in']} out {totals['tokens_out']}, "
        f"clean-finish {totals['clean_finish_rate']}, review iterations {totals['review_iterations']}"
        for name, totals in groups.items()
    ]


def _idle_lines(slot_idle: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for slot_id, totals in slot_idle["per_slot"].items():
        by_cause = ", ".join(f"{cause} {round(seconds, 3)}" for cause, seconds in totals["by_cause"].items())
        lines.append(f"idle slot {slot_id}: seconds {round(totals['idle_seconds'], 3)}, by cause: {by_cause}")
    lines.append(f"no orchestrator running: seconds {round(slot_idle['no_orchestrator_seconds'], 3)}")
    return lines


def _format_unaccounted(entry: dict[str, Any]) -> str:
    kind = str(entry.get("kind", ""))
    span = f"{round(float(entry['started_at']), 3)}..{round(float(entry['ended_at']), 3)}"
    seconds = round(float(entry["seconds"]), 3)
    if kind == "slot_recorded_late":
        recorded_from = round(float(entry["recorded_from"]), 3)
        return f"unaccounted slot {entry['slot_id']}: recorded from {recorded_from}, missing {span} ({seconds}s)"
    if kind == "orchestrator_stopped":
        return f"unaccounted orchestrator stopped: {span} ({seconds}s)"
    if kind == "window_start_unrecorded":
        return f"unaccounted window start: {span} ({seconds}s)"
    reason = str(entry.get("reason", ""))
    suffix = f" ({seconds}s, {reason})" if reason else f" ({seconds}s)"
    return f"unaccounted slot {entry['slot_id']}: {span}{suffix}"


def _slot_time_lines(slot_time: dict[str, Any]) -> list[str]:
    lines = [
        f"slot time {slot_id}: running {round(totals['running_seconds'], 3)}, "
        f"idle {round(totals['idle_seconds'], 3)}, "
        f"no_orchestrator {round(totals['no_orchestrator_seconds'], 3)}, "
        f"missing {round(totals['missing_seconds'], 3)}"
        for slot_id, totals in slot_time["per_slot"].items()
    ]
    lines.extend(_format_unaccounted(entry) for entry in slot_time.get("unaccounted", ()))
    if slot_time["incomplete"]:
        total_missing = round(sum(float(totals["missing_seconds"]) for totals in slot_time["per_slot"].values()), 3)
        lines.append(f"incomplete log: missing seconds {total_missing}, malformed lines {slot_time['malformed_lines']}")
    return lines


def _text_lines(payload: dict[str, object]) -> list[str]:
    lines: list[str] = []
    for label, key in (("slot", "per_slot"), ("agent/model", "per_agent_model"), ("card", "per_card")):
        lines.extend(_group_lines(label, cast("dict[str, dict[str, object]]", payload[key])))
    lines.extend(_idle_lines(cast("dict[str, Any]", payload["slot_idle"])))
    lines.extend(_slot_time_lines(cast("dict[str, Any]", payload["slot_time"])))
    lines.append(f"orchestrator tokens: {payload['orchestrator_tokens']}")
    return lines


def run(args: argparse.Namespace, *, now: Callable[[], float] | None = None) -> int:
    if args.schema:
        print(json.dumps(_SCHEMA, indent=2))
        return 0
    if args.log is None:
        raise SystemExit(_MISSING_LOG_MESSAGE)
    log_read = StageMetricsLog(args.log).read_log()
    present_time = None if args.until is not None else (now or _NOW_CLOCK)()
    payload = summarise(log_read, since=args.since, until=args.until, now=present_time)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("\n".join(_text_lines(payload)))
    return 0
