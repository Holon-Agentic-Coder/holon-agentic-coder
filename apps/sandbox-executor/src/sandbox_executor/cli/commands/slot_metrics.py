from __future__ import annotations

import argparse
import json
from typing import Any, cast

from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSE_DESCRIPTIONS
from sandbox_executor.orchestration.stage_metrics import (
    ORCHESTRATOR_GAP_SCHEMA,
    SLOT_IDLE_SCHEMA,
    STAGE_ATTEMPT_SCHEMA,
    StageMetricsLog,
)

ORDER = 72
_MISSING_LOG_MESSAGE = "slot-metrics: --log is required"
_HELP = (
    "Summarize the per-stage metrics log per slot, per agent and model and per card, and the idle time of every "
    "slot per cause, for a time window (zero LLM tokens)."
)
_SCHEMA: dict[str, object] = {
    **STAGE_ATTEMPT_SCHEMA,
    "slot_idle_row": SLOT_IDLE_SCHEMA,
    "orchestrator_gap_row": ORCHESTRATOR_GAP_SCHEMA,
    "idle_causes": IDLE_CAUSE_DESCRIPTIONS,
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


def _text_lines(payload: dict[str, object]) -> list[str]:
    lines: list[str] = []
    for label, key in (("slot", "per_slot"), ("agent/model", "per_agent_model"), ("card", "per_card")):
        lines.extend(_group_lines(label, cast("dict[str, dict[str, object]]", payload[key])))
    lines.extend(_idle_lines(cast("dict[str, Any]", payload["slot_idle"])))
    lines.append(f"orchestrator tokens: {payload['orchestrator_tokens']}")
    return lines


def run(args: argparse.Namespace) -> int:
    if args.schema:
        print(json.dumps(_SCHEMA, indent=2))
        return 0
    if args.log is None:
        raise SystemExit(_MISSING_LOG_MESSAGE)
    payload = summarise(StageMetricsLog(args.log).rows(), since=args.since, until=args.until)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("\n".join(_text_lines(payload)))
    return 0
