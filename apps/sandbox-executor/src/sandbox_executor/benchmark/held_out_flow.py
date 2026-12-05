from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType

from sandbox_executor.benchmark.pass_at_1 import BenchmarkTask, TaskHandler
from sandbox_executor.budgets import resolve_entropy_budget
from sandbox_executor.calibration_ev import evaluate_dual_ev_outcomes, is_matching_record
from sandbox_executor.execution_notes_format import own_execution_notes_for_branch, resolver_stage_pathspec
from sandbox_executor.flow.conflict_classes_lists import appended_list_union
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.test_evidence import recorded_test_pass_rate
from sandbox_executor.git_paths import is_metadata_path
from sandbox_executor.ledger.rows import build_execution_id, build_plan_id
from sandbox_executor.naming import distinct_stage_id, model_code, stage_id
from sandbox_executor.preflight import PreflightResult, PreflightStatus
from sandbox_executor.preflight_cooldown import parse_cooldown_ttl
from sandbox_executor.preflight_outage import connectivity_reason, format_outage_duration
from sandbox_executor.ref_names import RefTooLongError, ensure_chain_fits, root_intent_slug, truncate_derived_slug

COOLDOWN_CLOCK = datetime(2027, 1, 15, 8, 0, tzinfo=UTC).timestamp()
SAME_SECOND = 1796000000
SIBLING_PARENTS = ("I-1796000000-alpha", "I-1796000000-beta")


def _eval_flow_root_intent_slug(_task: BenchmarkTask) -> str:
    derived = root_intent_slug({}, "Grow HAC: held-out benchmark (>=30 tasks)!")
    truncated = truncate_derived_slug("grow-the-held-out-benchmark-to-thirty-tasks")
    return f"{derived},{truncated}"


def _eval_flow_chain_too_long(_task: BenchmarkTask) -> str:
    try:
        ensure_chain_fits("I-1-" + "x" * 200, "claude", "claude-opus-4-5")
    except RefTooLongError as error:
        return f"{type(error).__name__}: {error}"
    return "fits"


def _eval_flow_stage_id_model_code(_task: BenchmarkTask) -> str:
    plan_stage_id = stage_id("P", 1796369734, "claude-agent", "claude-opus-5-5")
    code = model_code("openrouter/openai/gpt-5.1-codex-mini")
    variant = distinct_stage_id("P-1-CLA-CO5.5", {"P-1-CLA-CO5.5", "P-1-CLA-CO5.5-2"})
    return f"{plan_stage_id},{code},{variant}"


def _eval_flow_cooldown_ttl_parse(_task: BenchmarkTask) -> str:
    provider_messages = (
        "429 Too Many Requests; Retry-After: 120",
        "Usage limit reached. Your limit resets in 2 hours.",
        "rate limited, retry after 3 seconds",
        "Quota exhausted until 2027-01-15T08:30:00Z",
        "quota exhausted for this model",
    )
    return ",".join(str(parse_cooldown_ttl(message, now=COOLDOWN_CLOCK)) for message in provider_messages)


def _probe_result(status: PreflightStatus, output_excerpt: str, hint: str, exit_code: int | None) -> PreflightResult:
    return PreflightResult(
        status=status,
        agent="claude",
        model="claude-opus-4-5",
        image="holon/agent:latest",
        exit_code=exit_code,
        output_excerpt=output_excerpt,
        hint=hint,
    )


def _eval_flow_outage_connectivity(_task: BenchmarkTask) -> str:
    probes = (
        _probe_result(PreflightStatus.UNKNOWN, "getaddrinfo ENOTFOUND api.example.com", "", 1),
        _probe_result(PreflightStatus.UNKNOWN, "", "", 1),
        _probe_result(PreflightStatus.OK, "", "", 0),
        _probe_result(PreflightStatus.UNKNOWN, "connection refused", "Provider cooldown active until later", None),
    )
    reasons = "|".join(str(connectivity_reason(probe)) for probe in probes)
    return f"{reasons}#{format_outage_duration(3725.4)}"


def _eval_flow_own_execution_notes(_task: BenchmarkTask) -> str:
    branches = ("I-1-a/P-2-b/E-3-c", "I-1-a/P-2-b", "I-1-a/E-3-c")
    own_notes = [own_execution_notes_for_branch(branch) for branch in branches]
    pathspec = resolver_stage_pathspec("I-1-a/P-2-b/E-3-c", False, ["-A"])
    return f"{own_notes}|{pathspec}"


def _eval_flow_test_pass_rate_validation(_task: BenchmarkTask) -> str:
    recorded_values: tuple[object, ...] = (True, 1, 0.5, float("nan"), 1.2, "0.9")
    return ",".join(str(recorded_test_pass_rate(value)) for value in recorded_values)


def _eval_flow_appended_list_union(_task: BenchmarkTask) -> str:
    merged_list = appended_list_union(
        "X = [\n    'a',\n]\n",
        "X = [\n    'a',\n    'b',\n]\n",
        "X = [\n    'a',\n    'c',\n]\n",
    )
    merged_dict = appended_list_union(
        "X = {\n    'a': 1,\n}\n",
        "X = {\n    'a': 1,\n    'b': 2,\n}\n",
        "X = {\n    'a': 1,\n    'b': 3,\n}\n",
    )
    return f"{merged_list!r}|{merged_dict!r}"


def _eval_flow_metadata_path(_task: BenchmarkTask) -> str:
    paths = ("plans/I-1/P-2.md", "./executions/E-1.md", "apps/x.py", "{old.txt => .holon/state.json}", "docs/plans.md")
    return ",".join(str(is_metadata_path(path)) for path in paths)


def _eval_flow_context_resume_drops_overlap_override(_task: BenchmarkTask) -> str:
    return str(FlowContext.from_dict({"allow_overlap": True, "token_reduce": False}).allow_overlap)


def _eval_flow_ids_differ_across_parents(_task: BenchmarkTask) -> str:
    plan_ids = [build_plan_id(SAME_SECOND, parent, "claude-agent", "claude-opus-5-5") for parent in SIBLING_PARENTS]
    plan_branches = [f"{parent}/{plan_id}" for parent, plan_id in zip(SIBLING_PARENTS, plan_ids, strict=True)]
    execution_ids = [
        build_execution_id(SAME_SECOND, branch, "claude-agent", "claude-opus-5-5") for branch in plan_branches
    ]
    # why: a correct id scheme may encode the parent in any form, so only the distinctness of the ids is checked
    return f"plan_ids_differ={len(set(plan_ids)) == 2};execution_ids_differ={len(set(execution_ids)) == 2}"


def _eval_calibration_dual_ev_no_rows(_task: BenchmarkTask) -> str:
    metrics = evaluate_dual_ev_outcomes([], "E-1", "I-1/P-2", 10.0, 2.5)
    return f"{metrics.ev_clean:.1f},{metrics.ev_with_bugs:.1f},{metrics.bug_ev_drag:.1f}"


def _eval_calibration_matching_record(_task: BenchmarkTask) -> str:
    records = (
        {"execution_id": "E-9", "plan_branch": "I-1/P-2"},
        {"execution_id": "E-1", "plan_branch": "I-7/P-8"},
        {"execution_id": "E-1"},
        {"execution_id": "E-1", "plan_branch": "I-1/P-2", "entry_type": "review"},
    )
    return ",".join(str(is_matching_record(record, "E-1", "I-1/P-2/E-1")) for record in records)


def _eval_calibration_entropy_budget_rejects_bool(_task: BenchmarkTask) -> str:
    boolean_over_text = resolve_entropy_budget({"entropy_budget": True}, {"entropy_budget": "12"})
    negative_over_nan = resolve_entropy_budget({"entropy_budget": -1.0}, {"entropy_budget": float("nan")})
    return f"{boolean_over_text},{negative_over_nan}"


FLOW_HANDLERS: Mapping[str, TaskHandler] = MappingProxyType(
    {
        "calibration-dual-ev-no-rows": _eval_calibration_dual_ev_no_rows,
        "calibration-entropy-budget-rejects-bool": _eval_calibration_entropy_budget_rejects_bool,
        "calibration-matching-record": _eval_calibration_matching_record,
        "flow-appended-list-union": _eval_flow_appended_list_union,
        "flow-chain-too-long": _eval_flow_chain_too_long,
        "flow-context-resume-drops-overlap-override": _eval_flow_context_resume_drops_overlap_override,
        "flow-cooldown-ttl-parse": _eval_flow_cooldown_ttl_parse,
        "flow-ids-differ-across-parents": _eval_flow_ids_differ_across_parents,
        "flow-metadata-path": _eval_flow_metadata_path,
        "flow-outage-connectivity": _eval_flow_outage_connectivity,
        "flow-own-execution-notes": _eval_flow_own_execution_notes,
        "flow-root-intent-slug": _eval_flow_root_intent_slug,
        "flow-stage-id-model-code": _eval_flow_stage_id_model_code,
        "flow-test-pass-rate-validation": _eval_flow_test_pass_rate_validation,
    }
)
