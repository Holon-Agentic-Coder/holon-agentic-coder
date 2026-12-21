# why: imports nothing from the flow package, so the calibration report and CLI read accounting without loading it.
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

COUNTER_KEYS = ("full_reviews", "scoped_reviews", "pipeline_runs", "pipeline_reruns", "approval_carry_overs")
CHURN_REASONS = ("target_merge", "bookkeeping", "ci_noise")
NON_DEFECT_CHURN = "non_defect_churn"
NOT_RECORDED = "not recorded"
PARTIAL = "partial"
PARTIAL_NOTE = "partial: counting began after a resume"
SEEN_EVENTS_LIMIT = 200
GENERATION = "generation"
ITERATION_WINDOWS = "iteration_windows"
ITERATION_WINDOW_COUNTS = ("window", "iterations", "cap")
REVIEW_LOOP = "review_loop"
REVIEW_LOOP_COUNTS = ("iterations", "cap")


def int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _valid_counts(record: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, int] | None:
    values = [record.get(key) for key in keys]
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in values):
        return None
    return {key: int(record[key]) for key in keys}


def _raw_record(source: Any) -> Any:
    if isinstance(source, Mapping):
        return source.get("review_accounting", source.get("accounting"))
    review_state = getattr(source, "review_state", None)
    return review_state.get("accounting") if isinstance(review_state, Mapping) else None


def _carried_review_loop(review_loop: Any) -> dict[str, Any] | None:
    if not isinstance(review_loop, Mapping) or not isinstance(review_loop.get("converged"), bool):
        return None
    counts = _valid_counts(review_loop, REVIEW_LOOP_COUNTS)
    return None if counts is None else {**counts, "converged": review_loop["converged"]}


def _review_stage_approved(context: Any) -> bool:
    # why: reads the review stage result duck-typed, so this module still imports nothing from the flow package.
    stage_results = getattr(context, "stage_results", None)
    review = stage_results.get("review") if isinstance(stage_results, Mapping) else None
    payload = getattr(review, "payload", None)
    consensus = payload.get("consensus") if isinstance(payload, Mapping) else None
    return isinstance(consensus, Mapping) and consensus.get("approved") is True


def _review_loop_of(source: Any, record: Mapping[str, Any]) -> dict[str, Any] | None:
    if isinstance(source, Mapping):
        return _carried_review_loop(record.get(REVIEW_LOOP))
    iterations = int_or_zero(getattr(source, "review_iterations_done", 0))
    if iterations <= 0:
        return None
    cap = int_or_zero(getattr(source, "max_review_iterations", 0))
    converged = _converged(_review_stage_approved(source), iterations, cap)
    return {"iterations": iterations, "cap": cap, "converged": converged}


def _converged(approved: bool, iterations: int, cap: int) -> bool:
    return approved and iterations <= cap


def settle_review_loop(accounting: Any, consensus: Mapping[str, Any]) -> None:
    review_loop = accounting.get(REVIEW_LOOP) if isinstance(accounting, dict) else None
    if isinstance(review_loop, dict):
        iterations, cap = int_or_zero(review_loop.get("iterations")), int_or_zero(review_loop.get("cap"))
        review_loop["converged"] = _converged(consensus.get("approved") is True, iterations, cap)


# why: a missing or malformed record reads as None ("not recorded"), never zeros: unknown must not read as no churn.
def accounting_of(source: Any) -> dict[str, Any] | None:
    record = _raw_record(source)
    if not isinstance(record, Mapping) or not isinstance(record.get(NON_DEFECT_CHURN), Mapping):
        return None
    counters = _valid_counts(record, COUNTER_KEYS)
    churn = _valid_counts(record[NON_DEFECT_CHURN], CHURN_REASONS)
    if counters is None or churn is None:
        return None
    accounting = {**counters, NON_DEFECT_CHURN: churn, PARTIAL: record.get(PARTIAL) is True}
    if (review_loop := _review_loop_of(source, record)) is not None:
        accounting[REVIEW_LOOP] = review_loop
    return accounting


def render_accounting_lines(accounting: Mapping[str, Any] | None) -> list[str]:
    if accounting is None:
        return [f"  Review churn   : {NOT_RECORDED}"]
    churn = accounting[NON_DEFECT_CHURN]
    partial = [f"  Review churn   : {PARTIAL_NOTE}"] if accounting.get(PARTIAL) else []
    return [
        *partial,
        f"  Reviews        : {accounting['full_reviews']} full, {accounting['scoped_reviews']} scoped; "
        f"carry-overs: {accounting['approval_carry_overs']}",
        f"  Pipelines      : {accounting['pipeline_runs']} run(s), {accounting['pipeline_reruns']} rerun(s)",
        f"  Non-defect churn: target merge {churn['target_merge']}, bookkeeping {churn['bookkeeping']}, "
        f"CI noise {churn['ci_noise']}",
    ]


def _accounting_state(context: Any) -> dict[str, Any]:
    state = context.review_state.get("accounting")
    if not isinstance(state, dict):
        state = {}
        context.review_state["accounting"] = state
        # why: a record created after review passes already ran missed their counts.
        if int_or_zero(getattr(context, "review_iterations_done", 0)) > 0:
            state[PARTIAL] = True
    for key in COUNTER_KEYS:
        state.setdefault(key, 0)
    churn = state.get(NON_DEFECT_CHURN)
    if not isinstance(churn, dict):
        churn = state[NON_DEFECT_CHURN] = {}
    for reason in CHURN_REASONS:
        churn.setdefault(reason, 0)
    if not isinstance(state.get("seen_events"), list):
        state["seen_events"] = []
    return state


def _validated_key(key: str, reason: str | None) -> None:
    if key == NON_DEFECT_CHURN:
        if reason not in CHURN_REASONS:
            raise ValueError(f"unknown non-defect churn reason: {reason!r}")
    elif key not in COUNTER_KEYS or reason is not None:
        raise ValueError(f"unknown review accounting counter: {key!r} (reason {reason!r})")


def count_accounting(context: Any, key: str, reason: str | None = None, event: str | None = None) -> bool:
    _validated_key(key, reason)
    state = _accounting_state(context)
    seen = state["seen_events"]
    if event is not None and event in seen:
        return False
    counters = state[NON_DEFECT_CHURN] if key == NON_DEFECT_CHURN else state
    name = str(reason) if key == NON_DEFECT_CHURN else key
    counters[name] = int_or_zero(counters.get(name)) + 1
    if event is not None:
        seen.append(event)
        del seen[:-SEEN_EVENTS_LIMIT]
    return True


def count_target_merge_churn(context: Any, target_sha: str, head_after: str = "") -> None:
    event = f"target_merge:{head_after or target_sha}"
    count_accounting(context, NON_DEFECT_CHURN, "target_merge", event=event)


def count_rejected_rereview_churn(context: Any, head: str, iteration: int) -> None:
    event = f"rejected_rereview:{head}:{iteration}"
    count_accounting(context, NON_DEFECT_CHURN, "bookkeeping", event=event)


def count_ci_noise_churn(context: Any, head: str, run_ids: Sequence[str], attempt: int) -> None:
    event = f"noise:{head}:{','.join(sorted(run_ids))}:{attempt}"
    count_accounting(context, NON_DEFECT_CHURN, "ci_noise", event=event)


def count_carry_over(context: Any, approved_head: str, merged_head: str) -> None:
    event = f"carry:{approved_head}:{merged_head}"
    if count_accounting(context, "approval_carry_overs", event=event):
        count_accounting(context, NON_DEFECT_CHURN, "target_merge")


def review_generation(context: Any) -> int:
    state = _accounting_state(context)
    return int_or_zero(state.get(GENERATION))


def iteration_windows_of(context: Any) -> list[dict[str, Any]]:
    record = _raw_record(context)
    raw = record.get(ITERATION_WINDOWS) if isinstance(record, Mapping) else None
    if not isinstance(raw, list):
        return []
    windows: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping) or not isinstance(item.get("reason"), str):
            continue
        counts = _valid_counts(item, ITERATION_WINDOW_COUNTS)
        if counts is not None and counts["window"] >= 1:
            windows.append({**counts, "reason": item["reason"]})
    return windows


def start_review_window(context: Any, *, reason: str = "approved_head_resume") -> dict[str, Any]:
    state = _accounting_state(context)
    windows = state.get(ITERATION_WINDOWS)
    if not isinstance(windows, list):
        windows = state[ITERATION_WINDOWS] = []
    entry = {
        "window": len(windows) + 1,
        "iterations": max(0, int_or_zero(getattr(context, "review_iterations_done", 0))),
        "cap": max(0, int_or_zero(getattr(context, "max_review_iterations", 0))),
        "reason": reason,
    }
    windows.append(entry)
    context.review_iterations_done = 0
    return entry


def _window_label(index: int, done: int, cap: int) -> str:
    return f"window {index}: {max(0, done)}/{max(0, cap)}"


def format_iteration_windows(windows: Sequence[Mapping[str, Any]], current_done: int, cap: int) -> str:
    parts = [
        _window_label(int_or_zero(w.get("window")), int_or_zero(w.get("iterations")), int_or_zero(w.get("cap")))
        for w in windows
    ]
    parts.append(_window_label(len(windows) + 1, int_or_zero(current_done), int_or_zero(cap)))
    return "; ".join(parts)


def restart_review_passes(context: Any) -> None:
    # why: touch the record before the counter resets, so a legacy checkpoint is still marked partial.
    state = _accounting_state(context)
    state[GENERATION] = int_or_zero(state.get(GENERATION)) + 1
    if int_or_zero(getattr(context, "review_iterations_done", 0)) > 0:
        start_review_window(context, reason="restart")
    context.review_iterations_done, context.carried_review_findings = 0, []
