from __future__ import annotations

import argparse
import json
from typing import cast

from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.stage_metrics import STAGE_ATTEMPT_SCHEMA, StageMetricsLog

ORDER = 72
_MISSING_LOG_MESSAGE = "slot-metrics: --log is required"
_HELP = (
    "Summarize the per-stage metrics log per slot, per agent and model and per card for a time window "
    "(zero LLM tokens)."
)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("slot-metrics", help=_HELP, description=_HELP)
    parser.add_argument("--log", default=None, help="Path to the stage metrics log (JSON lines).")
    parser.add_argument(
        "--since", type=float, default=None, help="Only attempts started at or after this epoch second."
    )
    parser.add_argument("--until", type=float, default=None, help="Only attempts ended at or before this epoch second.")
    parser.add_argument("--json", action="store_true", help="Print the summary payload as JSON.")
    parser.add_argument("--schema", action="store_true", help="Print the stage-attempt row schema as JSON and exit.")
    parser.set_defaults(_run=run)


def _group_lines(label: str, groups: dict[str, dict[str, object]]) -> list[str]:
    return [
        f"{label} {name}: attempts {totals['attempts']}, seconds {round(cast('float', totals['seconds']), 3)}, "
        f"tokens in {totals['tokens_in']} out {totals['tokens_out']}, "
        f"clean-finish {totals['clean_finish_rate']}, review iterations {totals['review_iterations']}"
        for name, totals in groups.items()
    ]


def _summary_group(payload: dict[str, object], key: str) -> dict[str, dict[str, object]]:
    return cast("dict[str, dict[str, object]]", payload[key])


def _text_lines(payload: dict[str, object]) -> list[str]:
    lines: list[str] = []
    for label, key in (("slot", "per_slot"), ("agent/model", "per_agent_model"), ("card", "per_card")):
        lines.extend(_group_lines(label, _summary_group(payload, key)))
    lines.append(f"orchestrator tokens: {payload['orchestrator_tokens']}")
    return lines


def run(args: argparse.Namespace) -> int:
    if args.schema:
        print(json.dumps(STAGE_ATTEMPT_SCHEMA, indent=2))
        return 0
    if args.log is None:
        raise SystemExit(_MISSING_LOG_MESSAGE)
    payload = summarise(StageMetricsLog(args.log).rows(), since=args.since, until=args.until)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("\n".join(_text_lines(payload)))
    return 0
