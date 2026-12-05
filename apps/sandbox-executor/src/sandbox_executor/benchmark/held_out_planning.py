from __future__ import annotations

import logging
from collections.abc import Mapping
from types import MappingProxyType

from sandbox_executor.benchmark.pass_at_1 import BenchmarkTask, TaskHandler
from sandbox_executor.budgets import ENV_STAGE_BUDGET_MINUTES, ENV_TURN_STALL, describe_budgets, load_budgets
from sandbox_executor.decomposition_rule import (
    DecompositionDecision,
    InvalidPlanDecisionError,
    parse_sub_intent_list,
)
from sandbox_executor.intent_assumption_rules import assumption_violations, default_assumptions_fields
from sandbox_executor.intent_payload_rules import check_intent_payload
from sandbox_executor.plan_artifact_format import is_own_plan_artifact
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev
from sandbox_executor.plan_paths import is_calibration_report_path, is_row_of_execution, plan_file_for_branch
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, parse_touch_set_section, score_touch_set
from sandbox_executor.touch_set_overlap import declared_overlap


def _touch_set_paths(plan_markdown: str) -> str:
    parsed = parse_touch_set_section(plan_markdown)
    if parsed is None:
        return ""
    return ",".join(entry.path for entry in parsed.entries)


def _eval_ev_negative_high_cost(_task: BenchmarkTask) -> str:
    metrics = PlanMetrics(p_success=0.4, impact=20.0, learning_value=1.0, entropy=12.0, cost=10.0)
    return f"{rounded_plan_ev(metrics, ev_lambda=0.3, ev_mu=0.5):.4f}"


def _eval_ev_positive_nominal(_task: BenchmarkTask) -> str:
    metrics = PlanMetrics(p_success=0.86, impact=65.0, learning_value=3.0, entropy=3.3, cost=8.0)
    return f"{rounded_plan_ev(metrics, ev_lambda=0.3, ev_mu=0.5):.4f}"


def _eval_touch_set_parse_filters_metadata(_task: BenchmarkTask) -> str:
    plan_markdown = "\n".join(
        (
            "## Touch Set",
            "```markdown",
            "- `apps/sandbox-executor/src/ignored.py`",
            "```",
            "- `plans/example/P-1.md`",
            "- `holon-knowledge/ledger/plans.jsonl`",
            "- `apps/sandbox-executor/src/a.py`",
            "- `apps/sandbox-executor/tests/test_a.py`",
        )
    )
    return _touch_set_paths(plan_markdown)


def _eval_touch_set_score_precision_recall(_task: BenchmarkTask) -> str:
    parsed = parse_touch_set_section("## Touch Set\n- `src/a.py`\n- `src/b.py`\n")
    if parsed is None:
        return ""
    score = score_touch_set(parsed, ["src/a.py", "src/c.py", "plans/P-1.md"])
    if score.precision is None or score.recall is None:
        return ""
    unpredicted = ",".join(score.unpredicted_paths)
    return f"precision={score.precision:.2f};recall={score.recall:.2f};unpredicted={unpredicted}"


def _eval_touch_set_ignores_prose_bullet(_task: BenchmarkTask) -> str:
    plan_markdown = "\n".join(
        (
            "## Touch Set",
            "- `apps/sandbox-executor/src/a.py`",
            "- Leave out plans/ and executions/ as the contract requires.",
        )
    )
    return _touch_set_paths(plan_markdown)


def _eval_touch_set_path_strips_trailing_colon(_task: BenchmarkTask) -> str:
    return _touch_set_paths("## Touch Set\n- a/b.py: adds the guard\n")


def _eval_touch_set_path_strips_bold_markup(_task: BenchmarkTask) -> str:
    return _touch_set_paths("## Touch Set\n- **a/b.py** adds\n")


def _eval_touch_set_symbols_strip_backticks(_task: BenchmarkTask) -> str:
    parsed = parse_touch_set_section("## Touch Set\n- `a/b.py` (symbols: `f`, `g`)\n")
    if parsed is None:
        return ""
    return ";".join(",".join(entry.symbols) for entry in parsed.entries)


def _eval_touch_set_declared_overlap_globs(_task: BenchmarkTask) -> str:
    own_paths = ("src/pkg/", "src/app/[id]/page.tsx", "plans/P-1.md")
    other_paths = ("src/pkg/*.py", "src/app/[id]/page.tsx", "plans/P-1.md")
    own, other = (
        TouchSet(entries=tuple(TouchSetEntry(path=path) for path in paths)) for paths in (own_paths, other_paths)
    )
    base_files = frozenset({"src/pkg/a.py", "src/pkg/b.txt", "src/pkg/sub/c.py", "src/app/i/page.tsx"})
    return ",".join(declared_overlap(own, other, base_files))


def _eval_plan_paths_child_intent_plan_file(_task: BenchmarkTask) -> str:
    child_intent_execution_branch = "I-1-a/P-2-CLA-CO4.5--1-child/P-3-CLA-CO4.5/E-4-CLA-CO4.5"
    return plan_file_for_branch(child_intent_execution_branch)


def _eval_plan_paths_calibration_report_path_shapes(_task: BenchmarkTask) -> str:
    paths = (
        "plans/I-1-a/P-2-b_calibration.md",
        "plans/legacy/P-2-b_calibration.md",
        "plans/docs/P-2-b_calibration.md",
        "plans/P-2-b_calibration.md",
    )
    return ",".join(str(is_calibration_report_path(path)) for path in paths)


def _eval_plan_paths_row_of_execution(_task: BenchmarkTask) -> str:
    rows = (
        {"execution_id": "E-4", "plan_branch": "I-1-a/P-2-b"},
        {"execution_id": "E-4", "plan_branch": "I-9-z/P-2-b"},
        {"execution_id": "E-4"},
        {"execution_id": "E-5", "plan_branch": "I-1-a/P-2-b"},
    )
    return ",".join(str(is_row_of_execution(row, "E-4", "I-1-a/P-2-b/E-4")) for row in rows)


def _eval_plan_artifact_own_files(_task: BenchmarkTask) -> str:
    paths = ("./plans/I-1-a/P-2-b.md", "./plans/I-1-a/P-2-b_calibration.md", "./plans/I-1-a/P-9-b.md")
    return ",".join(str(is_own_plan_artifact(path, "I-1-a/P-2-b/E-3-c")) for path in paths)


def _eval_decomposition_sub_intents_skip_placeholders(_task: BenchmarkTask) -> str:
    plan_markdown = "\n".join(
        (
            "## Sub-intent list",
            "- None.",
            "- (n/a)",
            "* * *",
            "- Add the parser",
            "  - nested detail",
            "- Add the parser",
            "```",
            "- Fenced item",
            "```",
            "## Touch Set",
            "- `src/a.py`",
        )
    )
    sub_intents = parse_sub_intent_list(plan_markdown)
    return ";".join(f"{item['slug']}|{item['description']}" for item in sub_intents)


def _eval_decomposition_row_rejects_stray_sub_intents(_task: BenchmarkTask) -> str:
    try:
        DecompositionDecision.from_plan_row({"decomposition_decision": "execute", "sub_intents": []})
    except InvalidPlanDecisionError as error:
        return f"{type(error).__name__}: {error}"
    return "accepted"


def _eval_budgets_describe_unlimited_and_zero(_task: BenchmarkTask) -> str:
    env = {
        ENV_STAGE_BUDGET_MINUTES["execute"]: "unlimited",
        ENV_STAGE_BUDGET_MINUTES["plan"]: "0",
        ENV_TURN_STALL: "0",
    }
    # why: the synthetic env deliberately trips load_budgets' warnings; keep them off benchmark output.
    budgets_logger = logging.getLogger("sandbox_executor.budgets")
    was_disabled = budgets_logger.disabled
    budgets_logger.disabled = True
    try:
        budgets = load_budgets(env)
    finally:
        budgets_logger.disabled = was_disabled
    return describe_budgets(budgets)[0]


def _eval_intent_scope_shape_violations(_task: BenchmarkTask) -> str:
    payload = {
        **default_assumptions_fields(),
        "goal": "Tighten the scope check.",
        "scope": ["src/", "src/*.py", "new: src/a.py (new)"],
    }
    return "||".join(check_intent_payload(payload).violations)


def _eval_intent_assumptions_required(_task: BenchmarkTask) -> str:
    intent_without_assumptions = {"goal": "x"}
    return "||".join(assumption_violations(intent_without_assumptions))


PLANNING_HANDLERS: Mapping[str, TaskHandler] = MappingProxyType(
    {
        "budgets-describe-unlimited-and-zero": _eval_budgets_describe_unlimited_and_zero,
        "decomposition-row-rejects-stray-sub-intents": _eval_decomposition_row_rejects_stray_sub_intents,
        "decomposition-sub-intents-skip-placeholders": _eval_decomposition_sub_intents_skip_placeholders,
        "ev-negative-high-cost": _eval_ev_negative_high_cost,
        "ev-positive-nominal": _eval_ev_positive_nominal,
        "intent-assumptions-required": _eval_intent_assumptions_required,
        "intent-scope-shape-violations": _eval_intent_scope_shape_violations,
        "plan-artifact-own-files": _eval_plan_artifact_own_files,
        "plan-paths-calibration-report-path-shapes": _eval_plan_paths_calibration_report_path_shapes,
        "plan-paths-child-intent-plan-file": _eval_plan_paths_child_intent_plan_file,
        "plan-paths-row-of-execution": _eval_plan_paths_row_of_execution,
        "touch-set-declared-overlap-globs": _eval_touch_set_declared_overlap_globs,
        "touch-set-ignores-prose-bullet": _eval_touch_set_ignores_prose_bullet,
        "touch-set-parse-filters-metadata": _eval_touch_set_parse_filters_metadata,
        "touch-set-path-strips-bold-markup": _eval_touch_set_path_strips_bold_markup,
        "touch-set-path-strips-trailing-colon": _eval_touch_set_path_strips_trailing_colon,
        "touch-set-score-precision-recall": _eval_touch_set_score_precision_recall,
        "touch-set-symbols-strip-backticks": _eval_touch_set_symbols_strip_backticks,
    }
)
